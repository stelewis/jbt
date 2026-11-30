"""Decode booking evidence and project authoritative determinations."""

from collections import defaultdict
from datetime import date
from typing import TYPE_CHECKING

from jbt.artifacts.projection import Evidence, Rows, projection_key
from jbt.domain.identity import action_id, child_id
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    BookingMethod,
    CarryingComponent,
    CategoryKind,
    FeeMethod,
    FeeTreatment,
    InventoryMethod,
    MeasurementKind,
    Money,
    OperationKind,
    PositionKind,
)
from jbt.domain.numbers import RoundingMode, RoundingPolicy
from jbt.domain.time import TimeRole
from jbt.model.actions import ActionScope, ApplicationRole
from jbt.model.booking import Book, BookInputs, Category, PositionPolicy
from jbt.model.inventory import (
    BookingPolicy,
    FeeAllocation,
    FeePolicy,
    Lot,
    OpeningFee,
    OpeningLot,
    Pool,
    StatedFeeSlice,
)
from jbt.model.ordering import Commutativity, SourceSequence
from jbt.model.pools import PoolPolicy, Quote
from jbt.model.quantity import Event, PositionPurpose, SupportKind, Validity
from jbt.runtime.project import (
    Declaration,
    boolean,
    document,
    exact,
    integer,
    nullable_text,
    objects,
    strings,
    text,
)

if TYPE_CHECKING:
    from collections.abc import Mapping

SEQUENCE_FIELD = "source.sequence"
SEQUENCE_DOMAIN = "source.sequence_domain"

BOOKING_DERIVATIONS = {
    "quantity-order-v1": {
        "version": 1,
        "precedence": (
            "Comparable effective instants or dates on shared positions; "
            "opening and transfer causality."
        ),
        "ties": (
            "Collective additive claim proof or property reductions-first "
            "nonnegativity; stable IDs serialize, never establish chronology."
        ),
    },
    "individual-cost-v1": {
        "version": 1,
        "lots": "Stable posting origin; broker labels retain source meaning only.",
        "allocation": "Remaining totals prorated under the declared rounding policy.",
        "weights": (
            "Carrying components, consideration, expenses and realized book result."
        ),
    },
    "pooled-cost-v1": {
        "version": 1,
        "allocation": "Atomic entry and proportional releases of remaining totals.",
        "conversion": "Evidenced component totals rounded at pool entry.",
        "transit": "One balance per stable reviewed transfer key.",
    },
    "corporate-action-v1": {
        "version": 1,
        "allocation": "Apply scoped terms and retain exact per-predecessor deltas.",
    },
}


def _key(value: object) -> SemanticKey:
    return SemanticKey(text(value, "inventory key"))


def _money(value: object) -> Money[SemanticKey]:
    money = document(value)
    return Money(exact(money["amount"]), _key(money["commodity_id"]))


def _rounding(value: object) -> RoundingPolicy:
    rounding = document(value)
    return RoundingPolicy(
        integer(rounding["scale"], "rounding scale"),
        RoundingMode(text(rounding["mode"], "rounding mode")),
    )


def _id(entity: EntityId, kind: RecordKind, value: object) -> RecordId:
    return RecordId(entity, kind, text(value, kind.value))


def _validity(item: Declaration) -> Validity:
    return Validity(item.valid_from, item.valid_to)


def _fee_reference(entity: EntityId, value: object) -> RecordId:
    reference = document(value)
    kinds = {
        "postings": RecordKind.LEG,
        "declarations": RecordKind.DECLARATION_REVISION,
        "lots": RecordKind.LOT,
        "disposals": RecordKind.DISPOSAL,
    }
    (identifier,) = strings(reference["key"], "reference key")
    return _id(entity, kinds[text(reference["table"], "reference table")], identifier)


def _opening_lot(
    entity: EntityId, item: Declaration, payload: Mapping[str, object]
) -> OpeningLot:
    return OpeningLot(
        _id(entity, RecordKind.DECLARATION_REVISION, item.revision),
        _id(entity, RecordKind.EVENT, payload["opening_txn_id"]),
        _key(payload["posting_key"]),
        _key(payload["position_id"]),
        _key(payload["origin_key"]),
        exact(payload["units"]),
        date.fromisoformat(text(payload["acquisition_date"], "acquisition date"))
        if payload["acquisition_date"] is not None
        else None,
        _key(payload["book_commodity_id"])
        if payload["book_commodity_id"] is not None
        else None,
        _money(payload["principal"]) if payload["principal"] is not None else None,
        tuple(
            OpeningFee(
                _key(fee["fee_key"]),
                _money(fee["amount"]),
                FeeTreatment(text(fee["treatment"], "fee treatment")),
            )
            for fee in objects(payload["fees"], "opening fees")
        ),
        boolean(payload["fees_complete"], "fees complete"),
        nullable_text(payload["broker_lot_id"], "broker lot"),
        _validity(item),
    )


def _pool_policy(
    entity: EntityId, item: Declaration, payload: Mapping[str, object]
) -> PoolPolicy:
    eligibility = document(payload["eligibility"])
    return PoolPolicy(
        Pool(
            _key(payload["pool_id"]),
            _key(payload["book_commodity_id"]),
            _id(entity, RecordKind.DECLARATION_REVISION, item.revision),
            None,
            _rounding(payload["rounding"]),
            FeeTreatment(text(payload["fee_treatment"], "pool fee treatment")),
            frozenset(
                _id(entity, RecordKind.LOT, value)
                for value in strings(eligibility["lot_ids"], "eligible lots")
            ),
        ),
        _key(payload["position_id"]),
        _id(entity, RecordKind.DECLARATION_REVISION, payload["booking_declaration_id"]),
        _validity(item),
        {
            (
                _id(entity, RecordKind.LOT, quote["lot_id"]),
                CarryingComponent(text(quote["component_kind"], "pool component")),
            ): Quote(
                _key(quote["source_commodity_id"]),
                _key(quote["target_commodity_id"]),
                exact(quote["rate"]),
                _rounding(quote["rounding"]),
                tuple(
                    _id(
                        entity,
                        RecordKind.SOURCE_RECORD
                        if ref["kind"] == "source_record"
                        else RecordKind.DECLARATION_REVISION,
                        ref["id"],
                    )
                    for ref in objects(quote["evidence"], "conversion evidence")
                ),
            )
            for quote in objects(payload["conversions"], "component conversion quotes")
        },
    )


def decode_inputs(
    entity: EntityId,
    declarations: tuple[tuple[Declaration, Mapping[str, object]], ...],
    *,
    dimensions: tuple[tuple[Declaration, Mapping[str, object]], ...],
) -> BookInputs:
    """Decode already-validated declarations without reopening payloads."""
    return BookInputs(
        tuple(
            PositionPolicy(
                SemanticKey(text(payload["position_id"], "position_id")),
                PositionKind(text(payload["position_kind"], "position_kind")),
                MeasurementKind(text(payload["measurement_kind"], "measurement_kind")),
                _validity(item),
                _id(entity, RecordKind.DECLARATION_REVISION, item.revision),
                InventoryMethod(text(payload["inventory_method"], "inventory method")),
                _id(
                    entity,
                    RecordKind.DECLARATION_REVISION,
                    payload["booking_declaration_id"],
                )
                if payload["booking_declaration_id"] is not None
                else None,
                PositionPurpose(text(payload["purpose"], "position purpose")),
            )
            for item, payload in declarations
            if item.kind == "position"
        ),
        tuple(
            Category(
                SemanticKey(text(payload["category_id"], "category_id")),
                CategoryKind(text(payload["category_type"], "category_type")),
            )
            for item, payload in dimensions
            if item.kind == "category"
        ),
        tuple(
            BookingPolicy(
                _id(entity, RecordKind.DECLARATION_REVISION, item.revision),
                frozenset(
                    SemanticKey(value)
                    for value in strings(payload["position_ids"], "booking positions")
                ),
                BookingMethod(text(payload["method"], "booking method")),
                TimeRole(
                    text(payload["acquisition_date_role"], "acquisition date role")
                ),
                _rounding(payload["rounding"]),
                _id(
                    entity,
                    RecordKind.DECLARATION_REVISION,
                    payload["fee_attribution_declaration_id"],
                ),
                _key(payload["result_category_id"])
                if payload["result_category_id"] is not None
                else None,
                _validity(item),
            )
            for item, payload in declarations
            if item.kind == "booking"
        ),
        tuple(
            FeePolicy(
                _id(entity, RecordKind.DECLARATION_REVISION, item.revision),
                FeeMethod(text(payload["method"], "fee method")),
                FeeTreatment(
                    text(payload["acquisition_treatment"], "acquisition treatment")
                ),
                _rounding(payload["rounding"]),
                tuple(
                    StatedFeeSlice(
                        _fee_reference(entity, entry["fee_source"]),
                        _fee_reference(entity, entry["target"]),
                        _money(entry["amount"]),
                    )
                    for entry in objects(payload["slices"], "fee slices")
                ),
                _validity(item),
            )
            for item, payload in declarations
            if item.kind == "fee_attribution"
        ),
        tuple(
            _opening_lot(entity, item, payload)
            for item, payload in declarations
            if item.kind == "opening_lot"
        ),
        action_scopes=tuple(
            ActionScope(
                _id(entity, RecordKind.DECLARATION_REVISION, item.revision),
                _key(payload["commodity_id"]),
                _validity(item),
                frozenset(
                    _key(value)
                    for value in strings(payload["account_ids"], "action accounts")
                ),
                frozenset(
                    _key(value)
                    for value in strings(payload["position_ids"], "action positions")
                ),
                frozenset(
                    _id(entity, RecordKind.LOT, value)
                    for value in strings(payload["lot_ids"], "action lots")
                ),
                frozenset(
                    _key(value)
                    for value in strings(payload["pool_ids"], "action pools")
                ),
            )
            for item, payload in declarations
            if item.kind == "action_scope"
        ),
        pools=tuple(
            _pool_policy(entity, item, payload)
            for item, payload in declarations
            if item.kind == "pool"
        ),
    )


def source_sequences(
    entity: EntityId,
    scope: str,
    observations: Mapping[str, list[Mapping[str, object]]],
    directions: Mapping[tuple[str, str], bool],
) -> dict[RecordId, SourceSequence | None]:
    """Resolve complete ordinal/domain pairs; retain malformed subject IDs."""
    result = {}
    for subject, rows in observations.items():
        record = _id(entity, RecordKind.SOURCE_RECORD, subject)
        by_name = {row["field_name"]: row for row in rows}
        ordinal = by_name.get(SEQUENCE_FIELD)
        domain = by_name.get(SEQUENCE_DOMAIN)
        result[record] = None
        if (
            len(rows) != len({SEQUENCE_FIELD, SEQUENCE_DOMAIN})
            or ordinal is None
            or domain is None
            or any(
                row["observation_kind"] != "source_field"
                or row["commodity_token"] is not None
                for row in rows
            )
            or ordinal["value_type"] != "decimal"
            or ordinal["decimal_value"] is None
            or domain["value_type"] != "text"
            or not isinstance(name := domain["text_value"], str)
        ):
            continue
        amount = exact(ordinal["decimal_value"])
        direction = directions.get((scope, name))
        if direction is not None and amount.scale == 0:
            result[record] = SourceSequence(
                record, _key(scope), _key(name), amount, direction
            )
    return result


def _evidence(event: Event, derivation: str) -> Evidence:
    if event.declaration is not None:
        return "declaration", event.declaration.value, "booking", derivation
    (selected,) = (
        support.source_record
        for support in event.support
        if support.kind == SupportKind.SELECTED
    )
    return "source_record", selected.value, "booking", derivation


def _effective_evidence(event: Event, derivation: str) -> tuple[Evidence, ...]:
    original = _evidence(event, derivation)
    correction = dict(event.corrections).get(f"{event.effective_role.value}_date")
    if correction is None:
        return (original,)
    return original, ("declaration", correction.value, "booking", derivation)


def _cost_policy(identifier: RecordId) -> Evidence:
    return "declaration", identifier.value, "booking", "individual-cost-v1"


def _project_fee(
    rows: Rows, fee: FeeAllocation, evidence: tuple[Evidence, ...]
) -> None:
    rows.add(
        "fee_allocations",
        {
            "fee_allocation_id": fee.identity.value,
            "fee_posting_id": fee.posting.value if fee.posting is not None else None,
            "opening_declaration_id": fee.opening.value
            if fee.opening is not None
            else None,
            "target_kind": fee.target.kind.value,
            "target_id": fee.target.value,
            "amount": fee.money.amount,
            "commodity_id": fee.money.commodity.value,
            "book_amount": fee.book_amount,
            "book_commodity_id": fee.money.commodity.value
            if fee.book_amount is not None
            else None,
            "treatment": fee.treatment.value,
            "method_declaration_id": fee.method.value,
        },
        evidence=(*evidence, _cost_policy(fee.method)),
    )


def _project_pool(rows: Rows, pool: Pool, position: SemanticKey) -> None:
    evidence: tuple[Evidence, ...] = tuple(
        ("declaration", item.value, "booking", "pooled-cost-v1")
        for item in (pool.declaration, pool.transfer)
        if item is not None
    )
    rows.add(
        "inventory_pools",
        {
            "pool_id": pool.identity.value,
            "position_id": position.value,
            "declaration_id": pool.declaration.value,
            "book_commodity_id": pool.currency.value,
            "transfer_declaration_id": pool.transfer.value if pool.transfer else None,
        },
        evidence=evidence,
    )


def _project_cost(rows: Rows, booked: Book, events: dict[RecordId, Event]) -> None:
    steps = {step.identity: step for step in booked.ordering.steps}
    sources: dict[RecordId, tuple[Evidence, ...]] = {}
    created: set[RecordId | SemanticKey] = set()
    for change in booked.changes:
        asset = change.asset
        lot = asset if isinstance(asset, Lot) else None
        pool = asset if isinstance(asset, Pool) else None
        creates_lot = (
            lot is not None and lot.step == change.step and lot.identity not in created
        )
        derivation = (
            "pooled-cost-v1"
            if pool is not None or change.kind == OperationKind.POOL_ENTRY
            else "individual-cost-v1"
        )
        evidence = (
            _evidence(events[steps[change.step].event], derivation),
            ("declaration", change.policy.value, "booking", derivation),
            *(
                ("declaration", item.value, "booking", derivation)
                for item in (
                    lot.opening if creates_lot and lot is not None else None,
                    change.transfer,
                    change.selection,
                    pool.declaration
                    if pool is not None and pool.declaration != change.policy
                    else None,
                )
                if item is not None
            ),
        )
        if pool is not None and pool.identity not in created:
            created.add(pool.identity)
            _project_pool(rows, pool, change.position)
        if creates_lot and lot is not None:
            created.add(lot.identity)
            rows.add(
                "lots",
                {
                    "lot_id": lot.identity.value,
                    "commodity_id": lot.commodity.value,
                    "creation_step_id": lot.step.value,
                    "origin_posting_id": lot.posting.value
                    if lot.parent is None
                    else None,
                    "parent_lot_id": lot.parent.value
                    if lot.parent is not None
                    else None,
                    "origin_key": lot.origin.value,
                    "acquisition_date": lot.acquired.isoformat()
                    if lot.acquired is not None
                    else None,
                    "book_commodity_id": lot.currency.value,
                },
                evidence=evidence,
            )
            if lot.opening is not None:
                rows.add(
                    "opening_lots",
                    {
                        "lot_id": lot.identity.value,
                        "declaration_id": lot.opening.value,
                        "broker_lot_id": lot.broker_lot,
                    },
                    evidence=_cost_policy(lot.opening),
                )
        if change.allocation not in sources:
            sources[change.allocation] = evidence
            rows.add(
                "inventory_allocations",
                {
                    "allocation_id": change.allocation.value,
                    "step_id": change.step.value,
                    "allocation_kind": "transformation"
                    if change.kind == OperationKind.ACTION
                    else change.kind.value,
                    "method_declaration_id": change.policy.value,
                    "action_id": change.action.value
                    if change.action is not None
                    else None,
                },
                evidence=evidence,
            )
        rows.add(
            "inventory_changes",
            {
                "change_id": change.identity.value,
                "allocation_id": change.allocation.value,
                "change_role": "source"
                if change.units.rational().numerator < 0
                else "target",
                "posting_id": change.posting.value,
                "position_id": change.position.value,
                "lot_id": lot.identity.value if lot is not None else None,
                "pool_id": pool.identity.value if pool is not None else None,
                "units_delta": change.units,
                "principal_delta": change.components.principal,
                "capitalized_fee_delta": change.components.capitalized_fee,
                "expensed_fee_delta": change.components.expensed_fee,
            },
            evidence=evidence,
        )
        for fee in change.fees:
            rows.add(
                "inventory_fee_changes",
                {
                    "change_id": change.identity.value,
                    "fee_allocation_id": fee.allocation.identity.value,
                    "amount_delta": fee.amount,
                    "book_amount_delta": fee.book_amount,
                },
                evidence=(*evidence, _cost_policy(fee.allocation.method)),
            )
    targets = {
        change.asset.identity: change.allocation
        for change in booked.changes
        if change.kind in {OperationKind.OPENING, OperationKind.ACQUISITION}
    }
    for disposal in booked.disposals:
        targets[disposal.identity] = disposal.change.allocation
        rows.add(
            "disposals",
            {
                "disposal_id": disposal.identity.value,
                "allocation_id": disposal.change.allocation.value,
                "proceeds_total": disposal.proceeds.amount,
                "proceeds_commodity_id": disposal.proceeds.commodity.value,
                "disposal_fees_total": disposal.fees,
                "fee_attribution_declaration_id": disposal.method.value,
            },
            evidence=(
                *sources[disposal.change.allocation],
                _cost_policy(disposal.method),
            ),
        )
    for fee in booked.fees:
        _project_fee(rows, fee, sources[targets[fee.target]])
    for conversion in booked.conversions:
        rows.add(
            "component_conversions",
            {
                "allocation_id": conversion.allocation.value,
                "component_kind": conversion.component.value,
                "source_amount": conversion.source.amount,
                "source_commodity_id": conversion.source.commodity.value,
                "target_amount": conversion.target.amount,
                "target_commodity_id": conversion.target.commodity.value,
                "rate": conversion.rate,
                "method_declaration_id": conversion.declaration.value,
            },
            evidence=tuple(
                dict.fromkeys(
                    (
                        *sources[conversion.allocation],
                        *(
                            (
                                "source_record"
                                if ref.kind == RecordKind.SOURCE_RECORD
                                else "declaration",
                                ref.value,
                                "booking",
                                "pooled-cost-v1",
                            )
                            for ref in conversion.evidence
                        ),
                    )
                ),
            ),
        )


def project_book(rows: Rows, booked: Book) -> None:
    """Publish determinations without choosing order or monetary semantics."""
    events = {event.identity: event for event in booked.resolution.events}
    steps = {step.identity: step for step in booked.ordering.steps}
    pool_steps = {
        change.step for change in booked.changes if isinstance(change.asset, Pool)
    }
    for sequence, step in enumerate(booked.ordering.steps):
        event = events[step.event]
        time = step.time
        fields = {
            "step_id": step.identity.value,
            "txn_id": step.event.value,
            "step_key": step.key.value,
            "sequence": sequence,
            "operation_kind": step.operation.value,
            "effective_date": step.when.isoformat(),
            **(
                {
                    "timestamp_date": time.date.isoformat(),
                    "timestamp_local": time.local,
                    "timestamp_offset_minutes": time.offset_minutes,
                    "timestamp_zone": time.zone,
                    "timestamp_precision": time.precision.value,
                    "timestamp_fraction_digits": time.fraction_digits,
                }
                if time is not None and time.local is not None
                else {}
            ),
        }
        derivation = (
            "corporate-action-v1"
            if step.operation == OperationKind.ACTION
            else "pooled-cost-v1"
            if step.identity in pool_steps
            else "individual-cost-v1"
            if any(change.cost_measured for change in step.changes)
            else "quantity-v1"
        )
        source = _evidence(event, derivation)
        rows.add(
            "book_steps",
            fields,
            evidence={
                field: _effective_evidence(event, derivation)
                if field == "effective_date"
                else (source,)
                for field in fields
            },
        )
        if (sequence_evidence := step.source_sequence) is not None:
            for name in (SEQUENCE_FIELD, SEQUENCE_DOMAIN):
                rows.add(
                    "observations",
                    {
                        "observation_id": projection_key(
                            "book-step-observation", step.identity.value, name
                        ),
                        "record_kind": "book_steps",
                        "record_id": f'["{step.identity.value}"]',
                        "field_name": name,
                        "observation_kind": "source_field",
                        "value_type": "decimal" if name == SEQUENCE_FIELD else "text",
                        "decimal_value": sequence_evidence.ordinal
                        if name == SEQUENCE_FIELD
                        else None,
                        "text_value": sequence_evidence.domain.value
                        if name == SEQUENCE_DOMAIN
                        else None,
                        "source_record_id": sequence_evidence.record.value,
                    },
                    evidence=None,
                )
    for edge in booked.ordering.dependencies:
        if edge.before not in steps or edge.after not in steps:
            continue
        evidence = tuple(
            item
            for key in (edge.before, edge.after)
            for item in _effective_evidence(
                events[steps[key].event], "quantity-order-v1"
            )
        )
        decision = (
            (_cost_policy(edge.declaration),) if edge.declaration is not None else ()
        )
        rows.add(
            "book_step_dependencies",
            {
                "before_step_id": edge.before.value,
                "after_step_id": edge.after.value,
                "constraint_kind": edge.kind.value,
                "declaration_id": edge.declaration.value if edge.declaration else None,
            },
            evidence={
                "constraint_kind": tuple(dict.fromkeys((*decision, *evidence))),
                "declaration_id": decision,
            },
        )
    postings = {row["posting_id"]: row for row in rows.tables["postings"]}
    event_values = {key.value: event for key, event in events.items()}
    cost_postings: dict[str, set[RecordId]] = defaultdict(set)
    for change in booked.changes:
        cost_postings[change.posting.value].update(
            item
            for item in (change.policy, change.selection, change.transfer)
            if item is not None
        )
    for weight in booked.weights:
        posting = postings[weight.posting.value]
        event = event_values[text(posting["txn_id"], "txn_id")]
        policies = cost_postings.get(weight.posting.value)
        if policies is not None:
            evidence = (
                _evidence(event, "individual-cost-v1"),
                *(
                    _cost_policy(policy)
                    for policy in sorted(policies, key=lambda item: item.value)
                ),
            )
        elif weight.transfer is not None:
            evidence = (
                ("declaration", weight.transfer.value, "booking", "transfer-v1"),
            )
        else:
            evidence = (_evidence(event, "quantity-v1"),)
        rows.add(
            "posting_weights",
            {
                "posting_id": weight.posting.value,
                "component_key": weight.component.value,
                "weight_kind": weight.kind.value,
                "commodity_id": weight.commodity.value,
                "amount": weight.amount,
            },
            evidence=evidence,
        )
    _project_cost(rows, booked, events)
    _project_applications(rows, booked, events)


def _project_applications(
    rows: Rows, booked: Book, events: dict[RecordId, Event]
) -> None:
    if not booked.applications:
        return
    effects = {
        child_id(
            action_id(event.identity),
            RecordKind.EFFECT,
            effect.key,
        ): event
        for event in events.values()
        if event.action is not None
        for effect in event.action.effects
    }
    steps = {step.identity: events[step.event] for step in booked.ordering.steps}
    for item in booked.applications:
        origin = effects[item.effect]
        evidence = tuple(
            dict.fromkeys(
                _evidence(event, "corporate-action-v1")
                for event in (origin, steps[item.step])
            )
        )
        if item.declaration is not None:
            evidence = (
                *evidence,
                ("declaration", item.declaration.value, "correction", None),
            )
        rows.add(
            "action_applications",
            {
                "effect_id": item.effect.value,
                "target_kind": item.kind.value,
                "target_id": item.target.value,
                "step_id": item.step.value,
                "application_role": item.role.value,
            },
            evidence=evidence,
        )
        if item.role == ApplicationRole.SETTLEMENT:
            identifier = projection_key(
                "action-settlement", origin.identity.value, item.target.value
            )
            for role, kind, member in (
                ("action", "transaction", origin.identity),
                ("cash", "posting", item.target),
            ):
                rows.add(
                    "links",
                    {
                        "link_id": identifier,
                        "link_kind": "action_settlement",
                        "member_role": role,
                        "member_kind": kind,
                        "member_id": member.value,
                        "origin": "correction"
                        if item.declaration is not None
                        else "declaration"
                        if origin.declaration is not None
                        else "derived",
                        "terms_declaration_id": None,
                    },
                    evidence=evidence,
                )


def commutativity_results(booked: Book, entity: EntityId) -> list[dict[str, object]]:
    """Carry actual model proofs into the independent check-stage payload."""
    descriptors = {step.identity: step for step in booked.ordering.descriptors}
    events = {
        event.identity: event
        for determination in booked.resolution.determinations
        for event in (
            (determination.event,)
            if determination.event is not None
            else determination.candidates
        )
    }
    checks = booked.ordering.commutativity or (
        Commutativity(steps=(), proofs=(), passed=True, unsafe_positions=frozenset()),
    )
    return [
        {
            "check_id": projection_key(
                "commutativity", [step.value for step in check.steps]
            ),
            "check_kind": "commutativity",
            "entity_id": entity.value,
            "status": "pass" if check.passed else "fail",
            "severity": "error",
            "expected": {"kind": "boolean", "value": True},
            "observed": {"kind": "boolean", "value": check.passed},
            "scope": [
                {"table": "book_steps", "key": [step.value]} for step in check.steps
            ],
            "evidence": [
                {"kind": kind, "id": identifier}
                for kind, identifier in sorted(
                    {
                        (kind, identifier)
                        for step in check.steps
                        for kind, identifier, _, _ in _effective_evidence(
                            events[descriptors[step].event], "quantity-order-v1"
                        )
                    }
                )
            ],
            "policy_declaration_ids": sorted(
                {
                    change.declaration.value
                    for step in check.steps
                    for change in descriptors[step].changes
                }
            ),
            "exception_declaration_id": None,
        }
        for check in checks
    ]


def inventory_issues(booked: Book) -> list[dict[str, object]]:
    """Expose the actual pre-step candidates, including on an aborted build."""
    return [
        {
            "code": issue.code.value,
            "event_id": issue.event.value,
            "posting_id": issue.posting.value,
            "position_id": issue.position.value,
            "requested_units": {
                "coefficient": issue.requested.coefficient,
                "scale": issue.requested.scale,
                "source_scale": issue.requested.source_scale,
            },
            "policy_declaration_id": issue.policy.value,
            "blocking": issue.blocking,
            "candidates": [
                {
                    "lot_id": holding.asset.identity.value,
                    "available_units": {
                        "coefficient": holding.units.coefficient,
                        "scale": holding.units.scale,
                        "source_scale": holding.units.source_scale,
                    },
                    "acquisition_date": holding.asset.acquired.isoformat()
                    if holding.asset.acquired is not None
                    else None,
                    "broker_lot_id": holding.asset.broker_lot,
                }
                for holding in issue.candidates
            ]
            + (
                [
                    {
                        "pool_id": issue.pool.asset.identity.value,
                        "available_units": {
                            "coefficient": issue.pool.units.coefficient,
                            "scale": issue.pool.units.scale,
                            "source_scale": issue.pool.units.source_scale,
                        },
                    }
                ]
                if issue.pool is not None
                else []
            ),
        }
        for issue in booked.issues
    ]
