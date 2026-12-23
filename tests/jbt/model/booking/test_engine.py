from dataclasses import replace
from datetime import date, timedelta

import pytest

from jbt.domain.actions import ActionKind, CashEffect, CorporateAction, UnitsEffect
from jbt.domain.decisions import (
    LotSelectionBody,
    LotSlice,
    OrderBody,
    ReviewBasisRef,
    decision_kind,
    structural_references,
)
from jbt.domain.guards import GuardOutcome
from jbt.domain.identity import AuthoredAnchor, Occurrence, child_id, event_id
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import (
    BookingMethod,
    BrokerMatch,
    CategoryKind,
    ComponentBasis,
    ComponentKind,
    FeeMethod,
    FeeTreatment,
    InventoryMethod,
    MeasurementKind,
    Money,
    OperationKind,
    PositionKind,
    PostingRole,
    StatedComponent,
    WeightKind,
)
from jbt.domain.journal import JournalEntry, JournalOperation, entry_digest
from jbt.domain.numbers import ExactDecimal, RoundingMode, RoundingPolicy
from jbt.domain.quantity import EventState, LegKind, ReviewState, equal, negate
from jbt.domain.review import compound_target
from jbt.domain.time import TimeRole
from jbt.model.booking.engine import Book, book
from jbt.model.booking.policy import (
    BookingPolicy,
    BookInputs,
    Category,
    FeePolicy,
    OpeningLot,
    PositionPolicy,
)
from jbt.model.booking.records import Lot
from jbt.model.booking.steps import ConstraintKind, Dependency, ProofKind
from jbt.model.events import (
    Determination,
    Event,
    EventKind,
    Leg,
    ResolutionStatus,
)
from jbt.model.findings import FindingCode
from jbt.model.policy import Position, PositionPurpose, Validity
from jbt.model.resolution import Resolution
from jbt.model.review import Decision

ENTITY = EntityId("invented-owner")
DECLARATION = RecordId(ENTITY, RecordKind.DECLARATION_REVISION, "d" * 64)
SHARES = SemanticKey("shares")


def cash_event(key: str, amount: str, kind: EventKind) -> Event:
    occurrence = Occurrence(AuthoredAnchor(SemanticKey(key)), SemanticKey("main"))
    cash = Leg(
        SemanticKey("cash"),
        LegKind.POSITION,
        SemanticKey("USD"),
        ExactDecimal.parse(amount),
        SemanticKey("bank"),
        SemanticKey("cash"),
        None,
        None,
        DECLARATION,
        role=PostingRole.CASH,
    )
    boundary = replace(
        cash,
        key=SemanticKey("boundary"),
        kind=LegKind.BOUNDARY,
        amount=negate(cash.amount),
        account=None,
        position=None,
        role=PostingRole.PRINCIPAL,
    )
    return Event(
        event_id(ENTITY, occurrence),
        occurrence,
        date(2026, 1, 1),
        kind,
        EventState.RECOGNIZED,
        ReviewState.IGNORED,
        None,
        None,
        (cash, boundary),
        (),
        DECLARATION,
        effective_role=TimeRole.POSTED,
    )


def resolution(events: tuple[Event, ...]) -> Resolution:
    return Resolution(
        tuple(Determination(e.identity, ResolutionStatus.RESOLVED, e) for e in events),
        (),
    )


def inputs(kind: PositionKind) -> BookInputs:
    return BookInputs(
        (
            PositionPolicy(
                SemanticKey("cash"),
                kind,
                MeasurementKind.QUANTITY,
                Validity(None, None),
                DECLARATION,
                InventoryMethod.QUANTITY,
                None,
            ),
        ),
        (
            Category(SemanticKey("expense"), CategoryKind.EXPENSE),
            Category(SemanticKey("income"), CategoryKind.INCOME),
            Category(SemanticKey("equity"), CategoryKind.EQUITY),
        ),
        (),
        (),
        (),
    )


def trade(key: str, units: str, cash: str, day: int) -> Event:
    event = cash_event(key, cash, EventKind.TRANSACTION)
    position, _ = event.legs
    principal = replace(
        position,
        key=SHARES,
        position=SHARES,
        commodity=SemanticKey("Q"),
        role=PostingRole.PRINCIPAL,
        amount=ExactDecimal.parse(units),
    )
    return replace(
        event,
        when=event.when + timedelta(days=day),
        legs=(position, principal),
    )


def individual_inputs(method: BookingMethod, role: TimeRole) -> BookInputs:
    context = inputs(PositionKind.CLAIM)
    validity = Validity(None, None)
    rounding = RoundingPolicy(2, RoundingMode.HALF_EVEN)
    return replace(
        context,
        positions=(
            *context.positions,
            PositionPolicy(
                SHARES,
                PositionKind.PROPERTY,
                MeasurementKind.COST,
                validity,
                DECLARATION,
                InventoryMethod.INDIVIDUAL,
                DECLARATION,
            ),
        ),
        bookings=(
            BookingPolicy(
                DECLARATION,
                frozenset({SHARES}),
                method,
                role,
                rounding,
                DECLARATION,
                SemanticKey("income"),
                validity,
            ),
        ),
        fees=(
            FeePolicy(
                DECLARATION,
                FeeMethod.PRO_RATA_UNITS,
                FeeTreatment.EXPENSED,
                rounding,
                (),
                validity,
            ),
        ),
    )


@pytest.mark.parametrize(
    ("units", "net_cash", "gross", "principal_weight", "wrong_net"),
    [("2", "-22", "20", "20", "-23"), ("-1", "-1", "1", "-1", "-2")],
)
def test_quantity_exchange_uses_stated_consideration_without_creating_cost(
    units: str, net_cash: str, gross: str, principal_weight: str, wrong_net: str
) -> None:
    context = inputs(PositionKind.CLAIM)
    positions = (
        *context.positions,
        PositionPolicy(
            SHARES,
            PositionKind.PROPERTY,
            MeasurementKind.QUANTITY,
            Validity(None, None),
            DECLARATION,
            InventoryMethod.QUANTITY,
            None,
        ),
    )
    exchange = trade("exchange", units, net_cash, 1)
    cash, shares = exchange.legs
    commission = replace(
        cash,
        key=SemanticKey("commission"),
        kind=LegKind.BOUNDARY,
        position=None,
        account=None,
        role=PostingRole.COMMISSION,
        amount=ExactDecimal.parse("2"),
    )
    principal = StatedComponent(
        SemanticKey("proceeds"),
        ComponentKind.PRINCIPAL,
        Money(ExactDecimal.parse(gross), cash.commodity),
        ComponentBasis.TOTAL,
    )
    shares = replace(shares, components=(principal,))
    prior = trade("prior", "1", "0", 0)
    opening = replace(
        prior,
        kind=EventKind.OPENING,
        legs=(prior.legs[1],),
        opening_offset=SemanticKey("equity"),
    )
    result = book(
        replace(context, positions=positions),
        resolution((opening, replace(exchange, legs=(cash, shares, commission)))),
    )
    assert not result.resolution.findings
    assert result.changes == result.disposals == result.fees == ()
    assert {
        (weight.kind, weight.amount.rational())
        for weight in result.weights
        if weight.commodity == cash.commodity
    } == {
        (WeightKind.PRINCIPAL, ExactDecimal.parse(principal_weight).rational()),
        (WeightKind.CONSIDERATION, ExactDecimal.parse(net_cash).rational()),
        (WeightKind.EXPENSE, ExactDecimal.parse("2").rational()),
    }

    wrong_cash = replace(cash, amount=ExactDecimal.parse(wrong_net))
    blocked = book(
        replace(context, positions=positions),
        resolution((opening, replace(exchange, legs=(wrong_cash, shares, commission)))),
    )
    assert not any(weight.commodity == cash.commodity for weight in blocked.weights)
    assert [
        (finding.code, finding.blocking) for finding in blocked.resolution.findings
    ] == [(FindingCode.BOOKING_BALANCE, True)]


@pytest.mark.parametrize(
    ("method", "role", "units", "expected"),
    [
        (BookingMethod.FIFO, TimeRole.POSTED, "-1", "10"),
        (BookingMethod.LIFO, TimeRole.POSTED, "-1", "20"),
        (BookingMethod.FIFO, TimeRole.TRADED, "-1", FindingCode.ACQUISITION_DATE),
        (BookingMethod.STRICT, TimeRole.POSTED, "-3", FindingCode.INVENTORY_SHORTAGE),
    ],
)
def test_method_selects_dated_lots_only_after_checking_availability(
    method: BookingMethod,
    role: TimeRole,
    units: str,
    expected: str | FindingCode,
) -> None:
    newer = trade("newer", "1", "-20", 2)
    older = trade("older", "1", "-10", 1)
    sale = trade("sale", units, "25", 3)
    result = book(individual_inputs(method, role), resolution((newer, sale, older)))
    if isinstance(expected, FindingCode):
        (issue,) = result.issues
        assert issue.code == expected
        assert len(issue.candidates) == 2
        assert result.disposals == ()
    else:
        (disposal,) = result.disposals
        assert disposal.change.components.principal == negate(
            ExactDecimal.parse(expected)
        )


@pytest.mark.parametrize(
    ("units", "expected"),
    [("-2", FindingCode.INVENTORY_SHORTAGE), ("-1", FindingCode.BASIS_UNKNOWN)],
)
def test_unknown_opening_preserves_units_but_does_not_invent_sale_basis(
    units: str,
    expected: FindingCode,
) -> None:
    event = trade("prior", "1", "0", 0)
    opening = replace(event, kind=EventKind.OPENING, legs=(event.legs[1],))
    introduced = OpeningLot(
        DECLARATION,
        opening.identity,
        SHARES,
        SHARES,
        SemanticKey("prior"),
        ExactDecimal.parse("1"),
        None,
        SemanticKey("USD"),
        None,
        (),
        fees_complete=False,
        broker_lot=None,
        validity=Validity(None, None),
    )
    context = replace(
        individual_inputs(BookingMethod.STRICT, TimeRole.POSTED), openings=(introduced,)
    )
    result = book(context, resolution((opening, trade("sale", units, "25", 1))))
    (issue,) = result.issues
    assert issue.code == expected
    assert result.disposals == ()
    (change,) = result.changes
    assert change.units == introduced.units
    assert change.components.principal is None
    assert result.weights == ()


@pytest.mark.parametrize("principal", [None, "60"])
def test_cash_in_lieu_requires_known_released_principal_and_capitalized_fees(
    principal: str | None,
) -> None:
    event = trade("opening", "3", "0", 0)
    cash, shares = event.legs
    opening = replace(event, kind=EventKind.OPENING, legs=(shares,))
    validity = Validity(None, None)
    introduced = OpeningLot(
        DECLARATION,
        opening.identity,
        SHARES,
        SHARES,
        SemanticKey("prior"),
        shares.amount,
        opening.when,
        cash.commodity,
        Money(ExactDecimal.parse(principal), cash.commodity) if principal else None,
        (),
        fees_complete=principal is None,
        broker_lot=None,
        validity=validity,
    )
    context = replace(
        individual_inputs(BookingMethod.STRICT, TimeRole.POSTED),
        openings=(introduced,),
        locations=tuple(
            Position(
                key,
                SemanticKey("bank"),
                commodity,
                None,
                None,
                None,
                validity,
                DECLARATION,
            )
            for key, commodity in (
                (SHARES, shares.commodity),
                (SemanticKey("cash"), cash.commodity),
            )
        ),
    )
    distribution = CashEffect(
        SemanticKey("cash"),
        cash.commodity,
        ExactDecimal.parse("2"),
        None,
        None,
        SemanticKey("cash"),
    )
    capital = replace(
        trade("capital", "0", "0", 1),
        kind=EventKind.CORPORATE_ACTION,
        legs=(),
        action=CorporateAction(
            ActionKind.RETURN_OF_CAPITAL,
            shares.commodity,
            (distribution,),
            None,
            None,
            None,
            None,
        ),
    )
    reverse = replace(
        trade("reverse", "0", "0", 2),
        kind=EventKind.CORPORATE_ACTION,
        legs=(),
        action=CorporateAction(
            ActionKind.REVERSE_SPLIT,
            shares.commodity,
            (
                UnitsEffect(
                    SemanticKey("reverse"),
                    shares.commodity,
                    ExactDecimal.parse("1"),
                    ExactDecimal.parse("2"),
                    None,
                    ExactDecimal.parse("1"),
                ),
                replace(distribution, per_unit=ExactDecimal.parse("80")),
            ),
            None,
            None,
            None,
            None,
        ),
    )
    events = (
        (opening, capital, reverse) if principal is not None else (opening, reverse)
    )
    result = book(context, resolution(events))
    assert [(issue.code, issue.scope) for issue in result.resolution.findings] == [
        (FindingCode.ACTION_BASIS, reverse.identity)
    ]
    assert not result.disposals
    assert [step.event for step in result.ordering.steps] == [
        event.identity for event in events[:-1]
    ]


def booking_decision(
    reviewed: Book, body: OrderBody | LotSelectionBody, *, prior: Decision | None = None
) -> Decision:
    entry = JournalEntry(
        1 if prior is None else 2,
        None if prior is None else entry_digest(prior.entry),
        ENTITY,
        SemanticKey("first" if prior is None else "second"),
        decision_kind(body),
        JournalOperation.RECORD,
        None,
        body.review.attempt_digest,
        "Synthetic booking evidence",
        "a" * 64,
    )
    references = structural_references(body)
    return Decision(
        entry,
        body,
        compound_target(
            tuple(
                target
                for target in reviewed.review_targets
                if target.reference in references
            )
        ),
    )


def test_same_day_disposal_requires_precedence_and_rejects_a_cycle() -> None:
    purchase = trade("purchase", "1", "-10", 0)
    sale = trade("sale", "-1", "25", 0)
    context = individual_inputs(BookingMethod.FIFO, TimeRole.POSTED)
    history = resolution((purchase, sale))
    result = book(context, history)
    assert {finding.code for finding in result.resolution.findings} == {
        FindingCode.MISSING_ORDER
    }
    assert result.ordering.steps == ()
    assert result.changes == ()
    assert result.disposals == ()
    buy_step, sell_step = (step.identity for step in result.ordering.descriptors)
    basis = ReviewBasisRef("b" * 64, "c" * 64)
    forward = booking_decision(result, OrderBody(ENTITY, basis, buy_step, sell_step))
    ordered = book(context, history, (forward,))
    assert [step.identity for step in ordered.ordering.steps] == [buy_step, sell_step]
    assert ordered.receipts[0].evaluation.outcome == GuardOutcome.APPLIED
    assert len(ordered.disposals) == 1
    back = booking_decision(
        ordered, OrderBody(ENTITY, basis, sell_step, buy_step), prior=forward
    )
    cycle = book(context, history, (forward, back))
    assert {finding.code for finding in cycle.resolution.findings} == {
        FindingCode.ORDER_CYCLE
    }
    assert cycle.changes == cycle.disposals == ()


def test_reviewed_lot_selection_uses_pre_step_holdings_and_fails_closed() -> None:
    context = individual_inputs(BookingMethod.STRICT, TimeRole.POSTED)
    first = trade("first", "2", "-20", 0)
    second = trade("second", "2", "-40", 1)
    sale = trade("sale", "-1", "25", 2)
    history = resolution((first, second, sale))
    before = book(context, history)
    (issue,) = before.issues
    assert issue.code == FindingCode.AMBIGUOUS_LOT
    picked = next(
        holding.asset
        for holding in issue.candidates
        if holding.asset.acquired == second.when
    )
    basis = ReviewBasisRef("b" * 64, "c" * 64)
    slice_ = LotSlice(SHARES, picked.identity, ExactDecimal.parse("1"))
    body = LotSelectionBody(ENTITY, basis, issue.posting, (slice_,))
    decided = booking_decision(before, body)
    result = book(context, history, (decided,))
    assert result.receipts[0].evaluation.outcome == GuardOutcome.APPLIED
    (disposal,) = result.disposals
    assert disposal.change.asset == picked
    assert disposal.change.components.principal == ExactDecimal("-20", 0, None)

    revised = trade("second", "2", "-60", 1)
    changed = book(context, resolution((first, revised, sale)), (decided,))
    assert changed.receipts[0].evaluation.outcome == GuardOutcome.CHANGED
    assert changed.disposals == ()

    invalid = booking_decision(
        before, replace(body, slices=(replace(slice_, position=SemanticKey("cash")),))
    )
    rejected = book(context, history, (invalid,))
    assert [item.code for item in rejected.issues] == [FindingCode.SELECTION_INVALID]
    assert rejected.disposals == ()

    first = replace(
        first, legs=(first.legs[0], replace(first.legs[1], broker_lot="FIRST"))
    )
    sale = replace(
        sale,
        legs=(
            sale.legs[0],
            replace(
                sale.legs[1], matches=(BrokerMatch("FIRST", ExactDecimal.parse("1")),)
            ),
        ),
    )
    stated = resolution((first, second, sale))
    unused = book(context, stated, (booking_decision(book(context, stated), body),))
    assert [item.code for item in unused.issues] == [FindingCode.SELECTION_UNUSED]
    assert unused.disposals == ()

    inactive = book(
        context,
        resolution((first, second, replace(sale, state=EventState.CANCELLED))),
        (decided,),
    )
    assert inactive.receipts[0].evaluation.outcome == GuardOutcome.MISSING
    assert FindingCode.SELECTION_UNUSED in {
        finding.code for finding in inactive.resolution.findings
    }


def test_order_guard_changes_when_the_source_selects_a_different_origin() -> None:
    context = individual_inputs(BookingMethod.FIFO, TimeRole.POSTED)
    first, second = (
        replace(fill, legs=(fill.legs[0], replace(fill.legs[1], broker_lot=label)))
        for label, units, cash, day in (
            ("FIRST", "1", "-10", 0),
            ("SECOND", "1", "-20", 1),
        )
        for fill in (trade(label, units, cash, day),)
    )
    sale = trade("sale", "-1", "25", 1)
    history = resolution((first, second, sale))
    reviewed = book(context, history)
    steps = {step.event: step.identity for step in reviewed.ordering.descriptors}
    body = OrderBody(
        ENTITY,
        ReviewBasisRef("b" * 64, "c" * 64),
        steps[second.identity],
        steps[sale.identity],
    )
    decision = booking_decision(reviewed, body)
    (disposal,) = book(context, history, (decision,)).disposals
    assert isinstance(disposal.change.asset, Lot)
    assert disposal.change.asset.broker_lot == "FIRST"

    revised = replace(
        sale,
        legs=(
            sale.legs[0],
            replace(
                sale.legs[1], matches=(BrokerMatch("SECOND", ExactDecimal.parse("1")),)
            ),
        ),
    )
    changed = book(context, resolution((first, second, revised)), (decision,))
    assert steps[sale.identity] in {
        item.identity for item in changed.ordering.descriptors
    }
    assert changed.receipts[0].evaluation.outcome == GuardOutcome.CHANGED
    assert not changed.disposals


def _fill_with_capitalized_fee(
    key: str, units: str, cash: str, fee: str, day: int
) -> Event:
    event = trade(key, units, cash, day)
    consideration, principal = event.legs
    charge = replace(
        consideration,
        key=SemanticKey("fee"),
        kind=LegKind.BOUNDARY,
        position=None,
        account=None,
        role=PostingRole.FEE,
        amount=ExactDecimal.parse(fee),
    )
    return replace(
        event, legs=(consideration, replace(principal, broker_lot=key), charge)
    )


def _custody_event(
    key: str, day: int, legs: tuple[Leg, ...], *, link: str = "custody"
) -> Event:
    event = cash_event(key, "0", EventKind.TRANSACTION)
    linked = tuple(
        replace(leg, transfer=DECLARATION, transfer_key=SemanticKey(link))
        for leg in legs
    )
    return replace(
        event,
        when=event.when + timedelta(days=day),
        legs=tuple(
            item
            for leg in linked
            for item in (
                leg,
                replace(
                    leg,
                    key=SemanticKey(f"{leg.key.value}-transit"),
                    account=SemanticKey("internal"),
                    position=SemanticKey("transit"),
                    role=PostingRole.CASH,
                    amount=negate(leg.amount),
                    broker_lot=None,
                    matches=(),
                    source_leg=leg.key,
                ),
            )
        ),
    )


TRANSIT = SemanticKey("transit")


def _transfer_inputs(*positions: SemanticKey) -> BookInputs:
    context = individual_inputs(BookingMethod.STRICT, TimeRole.POSTED)
    base = context.positions[-1]
    return replace(
        context,
        positions=(
            *context.positions,
            replace(
                base,
                position=TRANSIT,
                kind=PositionKind.CLAIM,
                purpose=PositionPurpose.IN_TRANSIT,
            ),
            *(replace(base, position=position) for position in positions),
        ),
        bookings=(
            replace(
                context.bookings[0], positions=frozenset({SHARES, TRANSIT, *positions})
            ),
        ),
        fees=(replace(context.fees[0], treatment=FeeTreatment.CAPITALIZED),),
    )


def test_fanout_requires_each_receipt_before_moving_any_cost_or_fees() -> None:
    first = _fill_with_capitalized_fee("FIRST", "4", "-44", "4", 0)
    second = _fill_with_capitalized_fee("SECOND", "6", "-132", "12", 1)
    native = replace(first.legs[1], broker_lot=None)
    departure = _custody_event(
        "departure",
        2,
        (
            replace(
                native,
                amount=ExactDecimal.parse("-6"),
                matches=tuple(
                    BrokerMatch(label, ExactDecimal.parse(units))
                    for label, units in (("FIRST", "2"), ("SECOND", "4"))
                ),
            ),
        ),
    )
    destinations = (SemanticKey("destination-a"), SemanticKey("destination-b"))
    arrival = _custody_event(
        "arrival",
        3,
        tuple(
            replace(
                native,
                key=position,
                position=position,
                account=SemanticKey("receiving"),
                amount=ExactDecimal.parse("3"),
            )
            for position in destinations
        ),
    )
    context = _transfer_inputs(*destinations)
    history = resolution((first, second, departure, arrival))
    basis = ReviewBasisRef("b" * 64, "c" * 64)
    blocked = book(context, history)
    left, right = blocked.issues
    assert left.candidates == right.candidates
    assert not any(change.position in destinations for change in blocked.changes)
    held = {item.asset.broker_lot: item.asset.identity for item in left.candidates}
    selections = tuple(
        LotSelectionBody(
            ENTITY,
            basis,
            issue.posting,
            tuple(
                LotSlice(TRANSIT, held[label], ExactDecimal.parse(units))
                for label, units in requested
            ),
        )
        for issue, requested in zip(
            (left, right),
            ((("FIRST", "2"), ("SECOND", "1")), (("SECOND", "3"),)),
            strict=True,
        )
    )
    assert all(
        issue.code == FindingCode.SELECTION_REQUIRED and issue.position == TRANSIT
        for issue in blocked.issues
    )
    first_decision = booking_decision(blocked, selections[0])
    partially_reviewed = book(context, history, (first_decision,))
    assert partially_reviewed.issues == (right,)
    assert not any(
        change.position in destinations for change in partially_reviewed.changes
    )
    decisions = (
        first_decision,
        booking_decision(blocked, selections[1], prior=first_decision),
    )
    booked = book(context, history, decisions)
    assert not booked.resolution.findings
    assert not booked.disposals
    assert len(booked.fees) == 2
    received = [
        item
        for item in booked.changes
        if item.kind == OperationKind.TRANSFER and item.position in destinations
    ]
    assert sorted(
        (
            (item.asset.broker_lot or "") if isinstance(item.asset, Lot) else "",
            item.units.coefficient,
            item.components.principal.coefficient if item.components.principal else "",
            item.components.capitalized_fee.coefficient
            if item.components.capitalized_fee
            else "",
        )
        for item in received
    ) == [
        ("FIRST", "2", "20", "2"),
        ("SECOND", "1", "20", "2"),
        ("SECOND", "3", "60", "6"),
    ]
    assert all(
        len(item.fees) == 1
        and item.fees[0].allocation in booked.fees
        and item.fees[0].amount == item.components.capitalized_fee
        for item in received
    )


def test_atomic_departures_allocate_on_frozen_basis_in_semantic_leg_order() -> None:
    destination = SemanticKey("destination")
    context = _transfer_inputs(destination)
    fill = _fill_with_capitalized_fee("origin", "3", "-0.04", "0.02", 0)
    native = replace(fill.legs[1], broker_lot=None)
    siblings = tuple(
        replace(native, key=SemanticKey(key), amount=ExactDecimal.parse("-1"))
        for key in ("first", "second")
    )
    arrival = replace(
        native, key=destination, position=destination, amount=ExactDecimal.parse("2")
    )
    for event_key, legs in (
        ("one", (*siblings, arrival)),
        ("four", (arrival, *reversed(siblings))),
    ):
        event = _custody_event(event_key, 1, legs)
        booked = book(context, resolution((fill, event)))
        assert not booked.issues
        changes = {
            item.posting: item for item in booked.changes if item.position != TRANSIT
        }
        for leg, amount in zip(
            (*siblings, arrival), ("-0.01", "0", "0.01"), strict=True
        ):
            change = changes[child_id(event.identity, RecordKind.LEG, leg.key)]
            expected = replace(ExactDecimal.parse(amount), source_scale=None)
            assert (
                change.components.principal
                == change.components.capitalized_fee
                == expected
            )
            assert change.fees[0].amount == change.fees[0].book_amount == expected

    excessive = _custody_event(
        "excessive",
        1,
        tuple(replace(leg, amount=ExactDecimal.parse("-2")) for leg in siblings),
    )
    blocked = book(context, resolution((fill, excessive)))
    (issue,) = blocked.issues
    assert issue.code == FindingCode.INVENTORY_SHORTAGE
    assert equal(issue.candidates[0].units, ExactDecimal.parse("3"))
    assert all(item.kind != OperationKind.TRANSFER for item in blocked.changes)


def test_distinct_transfer_balances_do_not_share_precedence_or_conflicts() -> None:
    other, destination = SemanticKey("other"), SemanticKey("destination")
    first = trade("first-fill", "1", "-10", 0)
    second = trade("other-fill", "1", "-20", 0)
    second = replace(
        second, legs=(second.legs[0], replace(second.legs[1], position=other))
    )
    left = _custody_event(
        "left",
        1,
        (replace(first.legs[1], amount=ExactDecimal.parse("-1")),),
        link="left",
    )
    right = _custody_event(
        "right",
        1,
        (replace(second.legs[1], amount=ExactDecimal.parse("-1")),),
        link="right",
    )
    arrival = _custody_event(
        "arrival", 2, (replace(second.legs[1], position=destination),), link="right"
    )

    booked = book(
        _transfer_inputs(other, destination),
        resolution((first, second, left, right, arrival)),
    )
    assert not booked.resolution.findings
    changes = [item for item in booked.changes if item.position == destination]
    assert len(changes) == 1
    assert changes[0].components.principal == ExactDecimal("20", 0, None)
    steps = {step.event: step.identity for step in booked.ordering.steps}
    assert [
        edge
        for edge in booked.ordering.dependencies
        if edge.after == steps[arrival.identity]
    ] == [
        Dependency(
            steps[right.identity],
            steps[arrival.identity],
            ConstraintKind.EFFECTIVE_TIME,
        )
    ]
    assert any(
        set(proof.steps) == {steps[left.identity], steps[right.identity]}
        and proof.passed
        and proof.proofs == (ProofKind.DISJOINT,)
        for proof in booked.ordering.commutativity
    )


@pytest.mark.parametrize(
    ("basis", "partial", "remaining", "consumed"),
    [
        ("10.005", "1", "2", ("-3.34", "-6.665")),
        ("0.006", "2.9", "0.1", ("0", "-0.006")),
    ],
)
def test_partial_sale_rounds_only_the_slice_and_full_close_releases_exact_remainder(
    basis: str,
    partial: str,
    remaining: str,
    consumed: tuple[str, str],
) -> None:
    events = (
        trade("buy", "3", f"-{basis}", 1),
        trade("partial", f"-{partial}", "1", 2),
        trade("close", f"-{remaining}", "1", 3),
    )
    result = book(
        individual_inputs(BookingMethod.STRICT, TimeRole.POSTED), resolution(events)
    )
    for disposal, amount in zip(result.disposals, consumed, strict=True):
        released = disposal.change.components.principal
        assert released is not None
        assert equal(released, ExactDecimal.parse(amount))


def test_disposal_apportions_small_proceeds_and_fee_rebates() -> None:
    buys = tuple(trade(f"buy-{day}", "1", "-1", day) for day in range(1, 6))
    sale = trade("sale", "-5", "0.08", 6)
    rebate = replace(
        sale.legs[0],
        key=SemanticKey("rebate"),
        kind=LegKind.BOUNDARY,
        position=None,
        account=None,
        category=SemanticKey("expense"),
        amount=ExactDecimal.parse("-0.05"),
        role=PostingRole.FEE,
    )
    sale = replace(sale, legs=(*sale.legs, rebate))
    result = book(
        individual_inputs(BookingMethod.FIFO, TimeRole.POSTED),
        resolution((*buys, sale)),
    )
    cent, zero = ExactDecimal("1", 2, None), ExactDecimal("0", 0, None)
    assert [row.proceeds.amount for row in result.disposals] == [
        cent,
        zero,
        cent,
        zero,
        cent,
    ]
    assert [row.fees for row in result.disposals] == [negate(cent)] * 5


@pytest.mark.parametrize(
    ("category", "role", "amount", "expected"),
    [
        ("expense", PostingRole.PRINCIPAL, "-5", WeightKind.EXPENSE),
        ("income", PostingRole.PRINCIPAL, "5", WeightKind.PRINCIPAL),
        ("equity", PostingRole.PRINCIPAL, "5", WeightKind.PRINCIPAL),
        (None, PostingRole.PRINCIPAL, "-5", WeightKind.PRINCIPAL),
        (None, PostingRole.FEE, "-5", WeightKind.EXPENSE),
        (None, PostingRole.ROUNDING, "5", WeightKind.ROUNDING),
    ],
)
def test_role_and_classification_choose_monetary_kind_without_changing_units(
    category: str | None, role: PostingRole, amount: str, expected: WeightKind
) -> None:
    event = cash_event("purchase", amount, EventKind.TRANSACTION)
    event = replace(
        event,
        legs=(
            event.legs[0],
            replace(
                event.legs[1],
                category=SemanticKey(category) if category else None,
                role=role,
            ),
        ),
    )
    result = book(inputs(PositionKind.CLAIM), resolution((event,)))
    assert [(w.kind, w.amount) for w in result.weights] == [
        (WeightKind.CONSIDERATION, ExactDecimal.parse(amount)),
        (expected, negate(ExactDecimal.parse(amount))),
    ]
    assert result.resolution.events == (event,)
    assert result.ordering.steps[0].footprint == frozenset((SemanticKey("cash"),))


def test_opening_causality_is_explicit_and_step_ids_survive_backfill() -> None:
    opening = cash_event("opening", "10", EventKind.OPENING)
    debit = cash_event("debit", "-5", EventKind.TRANSACTION)
    result = book(inputs(PositionKind.PROPERTY), resolution((debit, opening)))
    assert [s.event for s in result.ordering.steps] == [
        opening.identity,
        debit.identity,
    ]
    assert len(result.ordering.dependencies) == 1
    previous = {s.event: s.identity for s in result.ordering.steps}
    earlier = replace(
        cash_event("earlier", "1", EventKind.TRANSACTION), when=date(2025, 12, 31)
    )
    rebuilt = book(inputs(PositionKind.PROPERTY), resolution((debit, earlier, opening)))
    assert {
        s.event: s.identity for s in rebuilt.ordering.steps if s.event in previous
    } == previous


@pytest.mark.parametrize(
    "state", [EventState.PENDING, EventState.CANCELLED, EventState.RETRACTED]
)
def test_only_recognized_financial_events_are_booked(state: EventState) -> None:
    event = replace(cash_event("inactive", "-5", EventKind.TRANSACTION), state=state)
    note = replace(cash_event("note", "0", EventKind.NOTE), legs=())
    result = book(inputs(PositionKind.CLAIM), resolution((event, note)))
    assert result.resolution.events == (event, note)
    assert result.ordering.steps == result.weights == ()


def test_property_negative_quantity_blocks_its_event_but_keeps_review_candidate() -> (
    None
):
    event = cash_event("sale", "-1", EventKind.TRANSACTION)
    result = book(inputs(PositionKind.PROPERTY), resolution((event,)))
    assert result.resolution.events == ()
    assert result.resolution.determinations[0].status == ResolutionStatus.BLOCKED
    assert result.resolution.determinations[0].candidates == (event,)
    assert {f.code for f in result.resolution.findings} == {
        FindingCode.PROPERTY_NEGATIVE
    }
    assert result.weights == ()


def test_property_same_event_changes_are_atomic_even_with_a_negative_leg() -> None:
    event = cash_event("atomic", "-5", EventKind.TRANSACTION)
    event = replace(
        event,
        legs=(
            *event.legs,
            replace(
                event.legs[0],
                key=SemanticKey("return"),
                amount=ExactDecimal.parse("10"),
            ),
            replace(
                event.legs[1],
                key=SemanticKey("return-boundary"),
                amount=ExactDecimal.parse("-10"),
            ),
        ),
    )
    result = book(inputs(PositionKind.PROPERTY), resolution((event,)))
    assert not result.resolution.findings
    assert result.ordering.steps[0].changes[0].amount == ExactDecimal("5", 0, None)
    assert len(result.weights) == 4


@pytest.mark.parametrize("policies", [(), (MeasurementKind.COST,)])
def test_missing_or_unsupported_measurement_is_not_quantity_success(
    policies: tuple[MeasurementKind, ...],
) -> None:
    context = inputs(PositionKind.CLAIM)
    context = replace(
        context,
        positions=tuple(replace(context.positions[0], measurement=m) for m in policies),
    )
    event = cash_event("unsupported", "5", EventKind.TRANSACTION)
    result = book(context, resolution((event,)))
    assert {f.code for f in result.resolution.findings} == {FindingCode.BOOKING_POLICY}
    assert result.weights == result.ordering.steps == ()
