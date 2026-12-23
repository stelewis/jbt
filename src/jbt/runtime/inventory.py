"""Project booked inventory determinations without re-deciding them."""

from collections import defaultdict
from dataclasses import asdict
from typing import TYPE_CHECKING

from jbt.artifacts.projection import Evidence, Rows, projection_key
from jbt.domain.identity import action_id, child_id
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import OperationKind
from jbt.model.booking.policy import Pool
from jbt.model.booking.records import ApplicationRole, Lot
from jbt.model.booking.steps import Commutativity
from jbt.model.events import Event, SupportKind
from jbt.runtime.sources import SEQUENCE_DOMAIN, SEQUENCE_FIELD
from jbt.runtime.temporal import clock_fields

if TYPE_CHECKING:
    from jbt.model.booking.engine import Book
    from jbt.model.booking.records import BookChange, FeeAllocation
    from jbt.model.booking.steps import Step


def _booked(revision: RecordId, derivation: str) -> Evidence:
    return "declaration", revision.value, "booking", derivation


def _cost_policy(revision: RecordId) -> Evidence:
    return _booked(revision, "individual-cost-v1")


def _event_evidence(event: Event, derivation: str) -> Evidence:
    if event.declaration is not None:
        return _booked(event.declaration, derivation)
    (selected,) = (
        support.source_record
        for support in event.support
        if support.kind == SupportKind.SELECTED
    )
    return "source_record", selected.value, "booking", derivation


def _effective_evidence(event: Event, derivation: str) -> tuple[Evidence, ...]:
    original = _event_evidence(event, derivation)
    correction = dict(event.corrections).get(f"{event.effective_role.value}_date")
    if correction is None:
        return (original,)
    return original, _booked(correction, derivation)


def _step_rows(
    rows: Rows, step: Step, event: Event, *, sequence: int, pooled: bool
) -> None:
    time = step.time
    fields = {
        "step_id": step.identity,
        "txn_id": step.event,
        "step_key": step.key,
        "sequence": sequence,
        "operation_kind": step.operation,
        "effective_date": step.when,
        **(clock_fields(time) if time is not None and time.local is not None else {}),
    }
    if step.operation == OperationKind.ACTION:
        derivation = "corporate-action-v1"
    elif pooled:
        derivation = "pooled-cost-v1"
    elif any(change.cost_measured for change in step.changes):
        derivation = "individual-cost-v1"
    else:
        derivation = "quantity-v1"
    source = _event_evidence(event, derivation)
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
    ordinal = step.source_sequence
    if ordinal is None:
        return
    for name, value_type, value, text_value in (
        (SEQUENCE_FIELD, "decimal", ordinal.ordinal, None),
        (SEQUENCE_DOMAIN, "text", None, ordinal.domain),
    ):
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
                "value_type": value_type,
                "decimal_value": value,
                "text_value": text_value,
                "source_record_id": ordinal.record,
            },
            evidence=None,
        )


def _dependency_rows(rows: Rows, booked: Book, events: dict[RecordId, Event]) -> None:
    steps = {step.identity: step for step in booked.ordering.steps}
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
        decision = () if edge.declaration is None else (_cost_policy(edge.declaration),)
        rows.add(
            "book_step_dependencies",
            {
                "before_step_id": edge.before,
                "after_step_id": edge.after,
                "constraint_kind": edge.kind,
                "declaration_id": edge.declaration,
            },
            evidence={
                "constraint_kind": tuple(dict.fromkeys((*decision, *evidence))),
                "declaration_id": decision,
            },
        )


def _weight_rows(rows: Rows, booked: Book, events: dict[RecordId, Event]) -> None:
    postings = {row["posting_id"]: row for row in rows.tables["postings"]}
    by_txn = {key.value: event for key, event in events.items()}
    policies: dict[str, set[RecordId]] = defaultdict(set)
    for change in booked.changes:
        policies[change.posting.value].update(
            item
            for item in (change.policy, change.selection, change.transfer)
            if item is not None
        )
    for weight in booked.weights:
        event = by_txn[str(postings[weight.posting.value]["txn_id"])]
        cost = policies.get(weight.posting.value)
        if cost is not None:
            evidence = (
                _event_evidence(event, "individual-cost-v1"),
                *(
                    _cost_policy(policy)
                    for policy in sorted(cost, key=lambda item: item.value)
                ),
            )
        elif weight.transfer is not None:
            evidence = (_booked(weight.transfer, "transfer-v1"),)
        else:
            evidence = (_event_evidence(event, "quantity-v1"),)
        rows.add(
            "posting_weights",
            {
                "posting_id": weight.posting,
                "component_key": weight.component,
                "weight_kind": weight.kind,
                "commodity_id": weight.commodity,
                "amount": weight.amount,
            },
            evidence=evidence,
        )


def _pool_row(rows: Rows, pool: Pool, position: SemanticKey) -> None:
    rows.add(
        "inventory_pools",
        {
            "pool_id": pool.identity,
            "position_id": position,
            "declaration_id": pool.declaration,
            "book_commodity_id": pool.currency,
            "transfer_declaration_id": pool.transfer,
        },
        evidence=tuple(
            _booked(item, "pooled-cost-v1")
            for item in (pool.declaration, pool.transfer)
            if item is not None
        ),
    )


def _lot_rows(rows: Rows, lot: Lot, evidence: tuple[Evidence, ...]) -> None:
    rows.add(
        "lots",
        {
            "lot_id": lot.identity,
            "commodity_id": lot.commodity,
            "creation_step_id": lot.step,
            "origin_posting_id": lot.posting if lot.parent is None else None,
            "parent_lot_id": lot.parent,
            "origin_key": lot.origin,
            "acquisition_date": lot.acquired,
            "book_commodity_id": lot.currency,
        },
        evidence=evidence,
    )
    if lot.opening is not None:
        rows.add(
            "opening_lots",
            {
                "lot_id": lot.identity,
                "declaration_id": lot.opening,
                "broker_lot_id": lot.broker_lot,
            },
            evidence=_cost_policy(lot.opening),
        )


def _change_rows(
    rows: Rows, booked: Book, events: dict[RecordId, Event]
) -> dict[RecordId, tuple[Evidence, ...]]:
    """Publish changes and the assets they create; return allocation evidence."""
    steps = {step.identity: step for step in booked.ordering.steps}
    allocations: dict[RecordId, tuple[Evidence, ...]] = {}
    created: set[RecordId | SemanticKey] = set()
    for change in booked.changes:
        asset = change.asset
        lot = asset if isinstance(asset, Lot) else None
        pool = asset if isinstance(asset, Pool) else None
        new_lot = (
            lot
            if lot is not None
            and lot.step == change.step
            and lot.identity not in created
            else None
        )
        evidence = _change_evidence(
            change, events[steps[change.step].event], new_lot=new_lot
        )
        if pool is not None and pool.identity not in created:
            created.add(pool.identity)
            _pool_row(rows, pool, change.position)
        if new_lot is not None:
            created.add(new_lot.identity)
            _lot_rows(rows, new_lot, evidence)
        if change.allocation not in allocations:
            allocations[change.allocation] = evidence
            rows.add(
                "inventory_allocations",
                {
                    "allocation_id": change.allocation,
                    "step_id": change.step,
                    "allocation_kind": "transformation"
                    if change.kind == OperationKind.ACTION
                    else change.kind,
                    "method_declaration_id": change.policy,
                    "action_id": change.action,
                },
                evidence=evidence,
            )
        rows.add(
            "inventory_changes",
            {
                "change_id": change.identity,
                "allocation_id": change.allocation,
                "change_role": "source"
                if change.units.rational().numerator < 0
                else "target",
                "posting_id": change.posting,
                "position_id": change.position,
                "lot_id": None if lot is None else lot.identity,
                "pool_id": None if pool is None else pool.identity,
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
                    "change_id": change.identity,
                    "fee_allocation_id": fee.allocation.identity,
                    "amount_delta": fee.amount,
                    "book_amount_delta": fee.book_amount,
                },
                evidence=(*evidence, _cost_policy(fee.allocation.method)),
            )
    return allocations


def _change_evidence(
    change: BookChange, event: Event, *, new_lot: Lot | None
) -> tuple[Evidence, ...]:
    pool = change.asset if isinstance(change.asset, Pool) else None
    derivation = (
        "pooled-cost-v1"
        if pool is not None or change.kind == OperationKind.POOL_ENTRY
        else "individual-cost-v1"
    )
    revisions = (
        None if new_lot is None else new_lot.opening,
        change.transfer,
        change.selection,
        pool.declaration
        if pool is not None and pool.declaration != change.policy
        else None,
    )
    return (
        _event_evidence(event, derivation),
        _booked(change.policy, derivation),
        *(_booked(item, derivation) for item in revisions if item is not None),
    )


def _fee_row(rows: Rows, fee: FeeAllocation, evidence: tuple[Evidence, ...]) -> None:
    rows.add(
        "fee_allocations",
        {
            "fee_allocation_id": fee.identity,
            "fee_posting_id": fee.posting,
            "opening_declaration_id": fee.opening,
            "target_kind": fee.target.kind,
            "target_id": fee.target,
            "amount": fee.money.amount,
            "commodity_id": fee.money.commodity,
            "book_amount": fee.book_amount,
            "book_commodity_id": fee.money.commodity
            if fee.book_amount is not None
            else None,
            "treatment": fee.treatment,
            "method_declaration_id": fee.method,
        },
        evidence=(*evidence, _cost_policy(fee.method)),
    )


def _cost_rows(rows: Rows, booked: Book, events: dict[RecordId, Event]) -> None:
    allocations = _change_rows(rows, booked, events)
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
                "disposal_id": disposal.identity,
                "allocation_id": disposal.change.allocation,
                "proceeds_total": disposal.proceeds.amount,
                "proceeds_commodity_id": disposal.proceeds.commodity,
                "disposal_fees_total": disposal.fees,
                "fee_attribution_declaration_id": disposal.method,
            },
            evidence=(
                *allocations[disposal.change.allocation],
                _cost_policy(disposal.method),
            ),
        )
    for fee in booked.fees:
        _fee_row(rows, fee, allocations[targets[fee.target]])
    for conversion in booked.conversions:
        evidence = (
            *allocations[conversion.allocation],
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
        rows.add(
            "component_conversions",
            {
                "allocation_id": conversion.allocation,
                "component_kind": conversion.component,
                "source_amount": conversion.source.amount,
                "source_commodity_id": conversion.source.commodity,
                "target_amount": conversion.target.amount,
                "target_commodity_id": conversion.target.commodity,
                "rate": conversion.rate,
                "method_declaration_id": conversion.declaration,
            },
            evidence=tuple(dict.fromkeys(evidence)),
        )


def _application_rows(rows: Rows, booked: Book, events: dict[RecordId, Event]) -> None:
    if not booked.applications:
        return
    effects = {
        child_id(action_id(event.identity), RecordKind.EFFECT, effect.key): event
        for event in events.values()
        if event.action is not None
        for effect in event.action.effects
    }
    steps = {step.identity: events[step.event] for step in booked.ordering.steps}
    for item in booked.applications:
        origin = effects[item.effect]
        evidence = tuple(
            dict.fromkeys(
                _event_evidence(event, "corporate-action-v1")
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
                "effect_id": item.effect,
                "target_kind": item.kind,
                "target_id": item.target,
                "step_id": item.step,
                "application_role": item.role,
            },
            evidence=evidence,
        )
        if item.role != ApplicationRole.SETTLEMENT:
            continue
        identifier = projection_key(
            "action-settlement", origin.identity.value, item.target.value
        )
        if item.declaration is not None:
            provenance = "correction"
        elif origin.declaration is not None:
            provenance = "declaration"
        else:
            provenance = "derived"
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
                    "member_id": member,
                    "origin": provenance,
                },
                evidence=evidence,
            )


def project_book(rows: Rows, booked: Book) -> None:
    """Publish determinations without choosing order or monetary semantics."""
    events = {event.identity: event for event in booked.resolution.events}
    pool_steps = {
        change.step for change in booked.changes if isinstance(change.asset, Pool)
    }
    for sequence, step in enumerate(booked.ordering.steps):
        _step_rows(
            rows,
            step,
            events[step.event],
            sequence=sequence,
            pooled=step.identity in pool_steps,
        )
    _dependency_rows(rows, booked, events)
    _weight_rows(rows, booked, events)
    _cost_rows(rows, booked, events)
    _application_rows(rows, booked, events)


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
    result: list[dict[str, object]] = []
    for issue in booked.issues:
        candidates: list[dict[str, object]] = [
            {
                "lot_id": holding.asset.identity.value,
                "available_units": asdict(holding.units),
                "acquisition_date": holding.asset.acquired.isoformat()
                if holding.asset.acquired is not None
                else None,
                "broker_lot_id": holding.asset.broker_lot,
            }
            for holding in issue.candidates
        ]
        if issue.pool is not None:
            candidates.append(
                {
                    "pool_id": issue.pool.asset.identity.value,
                    "available_units": asdict(issue.pool.units),
                }
            )
        result.append(
            {
                "code": issue.code.value,
                "event_id": issue.event.value,
                "posting_id": issue.posting.value,
                "position_id": issue.position.value,
                "requested_units": asdict(issue.requested),
                "policy_declaration_id": issue.policy.value,
                "blocking": issue.blocking,
                "candidates": candidates,
            }
        )
    return result
