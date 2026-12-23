"""Project resolved determinations into catalog rows with their evidence."""

from copy import deepcopy
from dataclasses import asdict, dataclass
from datetime import date
from typing import TYPE_CHECKING

from jbt.artifacts.projection import Evidence, Rows, projection_key
from jbt.contracts.primitives import require
from jbt.domain.actions import BasisEffect, CashEffect, SymbolEffect, UnitsEffect
from jbt.domain.canonical import encode_json
from jbt.domain.identity import (
    AcquiredAnchor,
    AuthoredAnchor,
    SourceKeyAnchor,
    action_id,
    child_id,
    source_record_digest,
)
from jbt.domain.ids import RecordId, RecordKind
from jbt.domain.inventory import PostingRole
from jbt.domain.quantity import EventState, FactKind, LegKind
from jbt.domain.time import DATE_ROLES
from jbt.model.authority import balance_dispositions, coverage_segments
from jbt.model.events import EventKind, SupportKind, event_dates, leg_dates
from jbt.model.resolution import LinkKind
from jbt.runtime.declarations import CommodityDeclaration, DimensionDeclaration
from jbt.runtime.inventory import project_book
from jbt.runtime.temporal import clock_fields

if TYPE_CHECKING:
    from collections.abc import Mapping

    from jbt.domain.identity import Anchor
    from jbt.domain.ids import SemanticKey
    from jbt.model.booking.engine import Book
    from jbt.model.booking.policy import BookInputs
    from jbt.model.events import Event, Leg
    from jbt.model.resolution import Inputs, Resolution
    from jbt.runtime.declarations import Declaration


@dataclass(frozen=True, slots=True)
class Prepared:
    """Inputs, base rows, and supplemental fields keyed by source or event."""

    inputs: Inputs
    rows: Rows
    transaction_fields: Mapping[RecordId, Mapping[str, object]]
    booking: BookInputs


# Transfer provenance replaces source provenance for the rebooked side.
_TRANSFER_FIELDS = {"leg_kind", "account_id", "position_id", "category_id", "amount"}
# Stated figures that only a source leg can supply.
_STATED_WHEN_PRESENT = {
    "broker_lot_id",
    "price_per_unit",
    "price_commodity_id",
    "original_amount",
}
_STATED_ON_POSITIONS = {
    "amount",
    "original_commodity_id",
    "fx_rate_as_stated",
    "fx_base_commodity_id",
    "fx_quote_commodity_id",
}


def _json(value: object) -> str:
    return encode_json(value, integer_strings=False).decode().strip()


def _declared(revision: RecordId) -> Evidence:
    return "declaration", revision.value, "declaration", None


def _corrected(revision: RecordId) -> Evidence:
    return "declaration", revision.value, "correction", None


def declaration_rows(
    rows: Rows, declarations: tuple[Declaration, ...], *, horizon: date
) -> tuple[DimensionDeclaration, ...]:
    """Publish every revision and the dimension rows effective at the horizon."""
    selected: dict[tuple[str, SemanticKey], DimensionDeclaration] = {}
    for item in sorted(declarations, key=lambda d: d.validity.start or date.min):
        start, end = item.validity.start, item.validity.end
        rows.add(
            "declarations",
            {
                "declaration_id": item.revision,
                "declaration_key": item.key,
                "declaration_kind": item.kind,
                "revision_digest": item.revision,
                "document_path": "project.json",
                "document_locator": f"json:declarations/{item.key}/"
                f"{item.revision.value}",
                "payload_json": _json(item.payload),
                "valid_from": start,
                "valid_to": end,
            },
            evidence=None,
        )
        if isinstance(item, DimensionDeclaration):
            key = (item.kind, item.identity)
            previous = selected.get(key)
            if (
                previous is None
                or (previous.validity.start or date.min)
                < (start or date.min)
                <= horizon
            ):
                selected[key] = item
    for item in selected.values():
        logical = rows.specs[item.table]["logical_fields"]
        fields = {k: v for k, v in item.payload.items() if k in logical}
        if "declaration_id" in logical:
            fields["declaration_id"] = item.revision
        rows.add(item.table, fields, evidence=_declared(item.revision))
    _symbol_rows(rows, declarations)
    return tuple(selected.values())


def _symbol_rows(rows: Rows, declarations: tuple[Declaration, ...]) -> None:
    """Publish each alias once; its revisions must agree."""
    symbols: dict[SemanticKey, tuple[Mapping[str, object], RecordId]] = {}
    for item in declarations:
        if not isinstance(item, CommodityDeclaration):
            continue
        for term in item.symbols:
            fields = {**term.row, "commodity_id": item.identity.value}
            if term.symbol_id in symbols:
                require(
                    symbols[term.symbol_id][0] == fields,
                    "symbol_revision_conflict",
                    item.key,
                )
            symbols[term.symbol_id] = (fields, item.revision)
    for fields, revision in symbols.values():
        rows.add("commodity_symbols", fields, evidence=_declared(revision))


def _coverage_rows(rows: Rows, inputs: Inputs) -> None:
    for statement in inputs.statements:
        for part in statement.parts:
            if part.fact_kind != FactKind.MOVEMENT or part.point is not None:
                continue
            for start, end, eclipsed in coverage_segments(inputs, statement, part):
                rows.add(
                    "statement_coverage",
                    {
                        "statement_id": statement.identity,
                        "part_key": part.key,
                        "coverage_basis": part.basis,
                        "date_role": part.date_role,
                        "period_start": start,
                        "period_end": end,
                        "is_complete": part.complete,
                        "is_eclipsed": eclipsed,
                    },
                    evidence=None,
                )


def _drop_disposed_assertions(rows: Rows, inputs: Inputs) -> None:
    """Remove assertions that authority or replacement disposed of."""
    excluded = {
        projection_key("assertion", record.value)
        for record in balance_dispositions(inputs)
    }
    balances = {
        str(row["balance_id"])
        for row in rows.tables["balances"]
        if row["assertion_set_id"] in excluded
    }
    for table in ("balance_assertions", "balances"):
        rows.tables[table] = [
            row for row in rows.tables[table] if row["assertion_set_id"] not in excluded
        ]
    rows.tables["provenance"] = [
        row
        for row in rows.tables["provenance"]
        if not (
            row["record_kind"] in {"balance_assertions", "balances"}
            and any(
                identifier in str(row["record_id"])
                for identifier in excluded | balances
            )
        )
    ]


def _mark_eligibility(rows: Rows, inputs: Inputs) -> None:
    eligible = {
        m.source_record.value: m.when <= inputs.horizon for m in inputs.movements
    }
    for source in rows.tables["source_records"]:
        identifier = str(source["source_record_id"])
        if identifier in eligible:
            source["model_eligible"] = eligible[identifier]
        elif source["ignored_reason"] is not None:
            source["model_eligible"] = False


def _retained_record(event: Event) -> RecordId:
    """The record whose stated description the event carries."""
    if event.declaration is not None:
        return event.identity
    selected = tuple(
        support.source_record
        for support in event.support
        if support.kind == SupportKind.SELECTED
    )
    if event.state == EventState.RETRACTED:
        require(bool(event.support), "retracted_source_support", "projection")
        # Retraction has no live selection; keep the historical facts stable.
        return min(
            event.support, key=lambda support: support.source_record.value
        ).source_record
    require(len(selected) == 1, "selected_source_required", "projection")
    return selected[0]


def _anchor_columns(anchor: Anchor) -> dict[str, str]:
    match anchor:
        case AuthoredAnchor():
            kind, value = "declaration", anchor.record_key.value
        case SourceKeyAnchor():
            kind = "source_key"
            value = _json(
                [
                    anchor.namespace.value,
                    anchor.section.value,
                    anchor.key_domain.value,
                    anchor.source_key.value,
                ]
            )
        case AcquiredAnchor():
            kind, value = "source_record", source_record_digest(anchor)
    return {"anchor_kind": kind, "anchor_id": value}


def _identity_fields(event: Event, *, retired: bool) -> dict[str, object]:
    decision = event.identity_decision
    return {
        "record_kind": "transaction",
        "record_id": event.identity.value,
        **_anchor_columns(event.occurrence.anchor),
        "event_key": event.occurrence.event_key.value,
        "identity_state": "retired" if retired else "active",
        "decision_declaration_id": None if decision is None else decision.value,
    }


def _support_rows(rows: Rows, event: Event) -> None:
    identifier, event_key = event.identity.value, event.occurrence.event_key.value
    for support in event.support:
        decision = support.decision
        rows.add(
            "event_support",
            {
                "txn_id": identifier,
                "source_record_id": support.source_record.value,
                "event_key": event_key,
                "support_kind": support.kind.value,
            },
            evidence=None if decision is None else _corrected(decision),
        )
        if decision is None:
            continue
        key = [identifier, support.source_record.value, event_key]
        rows.add(
            "provenance",
            {
                "provenance_id": projection_key(
                    "event_support",
                    key,
                    "txn_id",
                    "declaration",
                    decision.value,
                ),
                "record_kind": "event_support",
                "record_id": _json(key),
                "field_name": "txn_id",
                "value_origin": "correction",
                "evidence_kind": "declaration",
                "evidence_id": decision.value,
                "derivation_id": None,
            },
            evidence=None,
        )


def _transaction_rows(
    rows: Rows,
    event: Event,
    retained: Mapping[str, object],
    evidence: Evidence,
) -> None:
    fields = {
        "description_as_stated": event.description,
        "links": [],
        **retained,
        "txn_id": event.identity,
        "event_kind": event.kind,
        "event_state": event.state,
        "payee": event.payee,
        "narration": event.narration,
        "review_state": event.review,
        "tags": list(event.tags),
        **{
            f"date_{role}": value
            for role, value in zip(DATE_ROLES, event_dates(event), strict=True)
        },
    }
    corrections = dict(event.corrections)
    rules: dict[str, tuple[RecordId, ...]] = {
        field.value.split(".")[1]: basis for field, basis in event.rules
    }

    def sources(key: str) -> tuple[Evidence, ...]:
        corrected = (
            f"{key.removeprefix('date_')}_date" if key.startswith("date_") else key
        )
        if corrected in corrections:
            return (_corrected(corrections[corrected]),)
        if key not in rules:
            return (evidence,)
        ruled = tuple(
            ("declaration", revision.value, "rule", "enrichment-rule-v1")
            for revision in rules[key]
        )
        if key == "tags" and retained.get("tags"):
            return (*ruled, evidence)
        return ruled

    rows.add("transactions", fields, evidence={key: sources(key) for key in fields})
    for role, time in event.times:
        rows.add(
            "event_times",
            {
                "record_kind": "transactions",
                "record_id": event.identity,
                "date_role": role,
                "time_mode": "value",
                **clock_fields(time),
            },
            evidence=evidence,
        )


def _action_rows(rows: Rows, event: Event, evidence: Evidence) -> None:
    """Publish terms even when the event is not yet recognized."""
    action = event.action
    if action is None:
        return
    identifier = action_id(event.identity)
    clock = dict(event.times).get(event.effective_role)
    rows.add(
        "corporate_actions",
        {
            "action_id": identifier,
            "txn_id": event.identity,
            "action_kind": action.kind,
            "commodity_id": action.commodity,
            "effective_date": event.when,
            "announcement_date": action.announcement,
            "record_date": action.record,
            "payment_date": action.payment,
            **({} if clock is None else clock_fields(clock)),
        },
        evidence=evidence,
    )
    for index, effect in enumerate(action.effects):
        fields: dict[str, object] = {
            "action_id": identifier,
            "effect_id": child_id(identifier, RecordKind.EFFECT, effect.key),
            "effect_key": effect.key,
            "effect_index": index,
            "input_commodity_id": action.commodity,
        }
        if not isinstance(effect, SymbolEffect):
            fields["scope_declaration_id"] = effect.scope
        match effect:
            case UnitsEffect():
                fields |= {
                    "effect_kind": "units",
                    "resulting_commodity_id": effect.commodity,
                    "ratio_numerator": effect.numerator,
                    "ratio_denominator": effect.denominator,
                    "unit_increment": effect.increment,
                }
            case CashEffect():
                fields |= {
                    "effect_kind": "cash",
                    "cash_commodity_id": effect.commodity,
                    "cash_per_unit": effect.per_unit,
                    "cash_total": effect.total,
                    "cash_position_id": effect.position,
                }
            case BasisEffect():
                fields |= {
                    "effect_kind": "basis",
                    "basis_commodity_id": effect.commodity,
                    "basis_per_unit": effect.per_unit,
                    "basis_total": effect.total,
                    "basis_fraction": effect.fraction,
                    "output_effect_key": effect.output,
                }
            case SymbolEffect():
                fields |= {"effect_kind": "symbol", "symbol_id": effect.symbol}
        rows.add("corporate_action_effects", fields, evidence=evidence)


def _posting_evidence(
    leg: Leg, fields: Mapping[str, object], derived: Evidence, stated: Evidence
) -> dict[str, tuple[Evidence, ...]]:
    """Attribute each posting field to the determination that set it."""
    corrections = dict(leg.corrections)

    def sources(key: str) -> tuple[Evidence, ...]:
        if (
            leg.transfer is not None
            and leg.source_leg is not None
            and key in _TRANSFER_FIELDS
        ):
            if leg.policy is None or key not in {"account_id", "position_id"}:
                return (derived,)
            return derived, _declared(leg.policy)
        if key in corrections:
            return (_corrected(corrections[key]),)
        if key.startswith("date_"):
            date_name = f"{key.removeprefix('date_').removesuffix('_mode')}_date"
            if date_name in corrections:
                return (_corrected(corrections[date_name]),)
        if key == "category_id" and leg.rules:
            return tuple(
                ("declaration", revision.value, "rule", "enrichment-rule-v1")
                for revision in leg.rules
            )
        if (key in _STATED_WHEN_PRESENT and fields[key] is not None) or (
            key in _STATED_ON_POSITIONS and leg.kind == LegKind.POSITION
        ):
            return (stated,)
        return (derived,)

    return {key: sources(key) for key in fields}


def _posting_fields(leg: Leg) -> dict[str, object]:
    price = leg.price
    fields = {
        "commodity_id": leg.commodity,
        "amount": leg.amount,
        "account_id": leg.account,
        "position_id": leg.position,
        "category_id": leg.category,
        "posting_role": leg.role,
        "leg_kind": leg.kind,
        "symbol_as_stated": leg.symbol,
        "price_per_unit": None if price is None else price.amount,
        "price_commodity_id": None if price is None else price.commodity,
        "original_amount": leg.original_amount,
        "broker_lot_id": leg.broker_lot,
        "original_commodity_id": leg.original_commodity,
        "fx_rate_as_stated": leg.fx_rate,
        "fx_base_commodity_id": leg.fx_base_commodity,
        "fx_quote_commodity_id": leg.fx_quote_commodity,
    }
    for role, leg_date in zip(DATE_ROLES, leg_dates(leg), strict=True):
        fields[f"date_{role}_mode"] = leg_date.mode
        fields[f"date_{role}"] = leg_date.value
    return fields


def _posting_rows(
    rows: Rows, event: Event, evidence: Evidence, step_id: str | None
) -> None:
    for index, leg in enumerate(event.legs):
        stated: Evidence = evidence
        if event.action_movement_source is not None and leg.symbol is not None:
            source = event.action_movement_source.value
            stated = ("source_record", source, "extracted", None)
        elif event.action is not None and leg.symbol is None:
            stated = (evidence[0], evidence[1], "action", "corporate-action-v1")
        derived: Evidence = (evidence[0], evidence[1], "booking", "quantity-v1")
        if leg.transfer is not None:
            derived = ("declaration", leg.transfer.value, "booking", "transfer-v1")
        elif leg.role == PostingRole.BOOK_RESULT and leg.policy is not None:
            derived = (
                "declaration",
                leg.policy.value,
                "booking",
                "individual-cost-v1",
            )
        posting = event.leg_id(leg).value
        fields = {
            "posting_id": posting,
            "posting_index": index,
            "txn_id": event.identity,
            "step_id": step_id,
            **_posting_fields(leg),
        }
        rows.add(
            "postings",
            fields,
            evidence=_posting_evidence(leg, fields, derived, stated),
        )
        _leg_observations(rows, leg, posting, stated)


def _leg_observations(rows: Rows, leg: Leg, posting: str, evidence: Evidence) -> None:
    subject = {
        "record_kind": "postings",
        "record_id": _json([posting]),
        "source_record_id": evidence[1] if evidence[0] == "source_record" else None,
        "declaration_id": evidence[1] if evidence[0] == "declaration" else None,
    }
    for item in leg.components:
        name = f"component.{item.kind.value}.{item.basis.value}:{item.key.value}"
        rows.add(
            "observations",
            {
                **subject,
                "observation_id": projection_key("leg-observation", posting, name),
                "field_name": name,
                "observation_kind": "source_field",
                "value_type": "decimal",
                "decimal_value": item.money.amount,
                "commodity_id": item.money.commodity,
            },
            evidence=None,
        )
    for index, match in enumerate(leg.matches):
        rows.add(
            "observations",
            {
                **subject,
                "observation_id": projection_key("broker-lot-match", posting, index),
                "field_name": "broker.lot_match",
                "observation_kind": "broker_match",
                "value_type": "text",
                "text_value": _json(
                    {
                        "broker_lot_id": match.label,
                        "units": asdict(match.units),
                        "match_index": index,
                    }
                ),
            },
            evidence=None,
        )


def _event_rows(
    rows: Rows,
    prepared: Prepared,
    event: Event,
    *,
    retired: bool,
    step_id: str | None,
) -> None:
    retained_id = _retained_record(event)
    retained = prepared.transaction_fields.get(retained_id, {})
    evidence: Evidence = (
        _declared(event.declaration)
        if event.declaration is not None
        else ("source_record", retained_id.value, "extracted", None)
    )
    identity = _identity_fields(event, retired=retired)
    decision = event.identity_decision
    rows.add(
        "economic_identities",
        identity,
        evidence=None if decision is None else _corrected(decision),
    )
    if not retired:
        _support_rows(rows, event)
    _transaction_rows(rows, event, retained, evidence)
    if event.action is not None:
        _action_rows(rows, event, evidence)
        rows.add(
            "economic_identities",
            {
                **identity,
                "record_kind": "corporate_action",
                "record_id": action_id(event.identity).value,
            },
            evidence=None,
        )
    _posting_rows(rows, event, evidence, step_id)


def _link_rows(rows: Rows, resolution: Resolution) -> None:
    for link in resolution.links:
        if link.kind == LinkKind.ACTION_SETTLEMENT:
            continue
        identifier = projection_key("reviewed-link", link.key.value)
        for member in link.members:
            rows.add(
                "links",
                {
                    "link_id": identifier,
                    "link_kind": link.kind,
                    "member_role": member.role,
                    "member_kind": member.kind,
                    "member_id": member.identity,
                    "origin": "correction",
                },
                evidence=_corrected(link.decision),
            )


def project_resolution(
    prepared: Prepared, booked: Book
) -> dict[str, list[dict[str, object]]]:
    """Emit catalog grains from determinations while retaining source evidence."""
    resolution = booked.resolution
    steps = {step.event: step.identity.value for step in booked.ordering.steps}
    rows = deepcopy(prepared.rows)
    _coverage_rows(rows, prepared.inputs)
    _drop_disposed_assertions(rows, prepared.inputs)
    _mark_eligibility(rows, prepared.inputs)
    for event in sorted(
        resolution.events,
        key=lambda e: (e.when, e.kind != EventKind.OPENING, e.identity.value),
    ):
        _event_rows(
            rows,
            prepared,
            event,
            retired=event.identity in resolution.retired,
            step_id=steps.get(event.identity),
        )
    _link_rows(rows, resolution)
    project_book(rows, booked)
    return rows.finish()
