from dataclasses import replace
from datetime import date, timedelta

import pytest

from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.domain.inventory import OperationKind, PositionKind
from jbt.domain.numbers import ExactDecimal
from jbt.domain.time import Precision, TimeObservation
from jbt.model.booking.ordering import order
from jbt.model.booking.policy import SourceSequence
from jbt.model.booking.steps import (
    ConstraintKind,
    Dependency,
    ProofKind,
    QuantityChange,
    Step,
)
from jbt.model.findings import FindingCode

ENTITY = EntityId("invented-owner")
DECLARATION = RecordId(ENTITY, RecordKind.DECLARATION_REVISION, "d" * 64)
DAY = date(2026, 1, 1)


def step(key: str, amount: str, kind: PositionKind, day: int) -> Step:
    return Step(
        RecordId(ENTITY, RecordKind.STEP, key.zfill(64)),
        RecordId(ENTITY, RecordKind.EVENT, key.zfill(64)),
        SemanticKey("quantity"),
        OperationKind.QUANTITY,
        DAY + timedelta(days=day),
        None,
        (
            QuantityChange(
                SemanticKey("cash"), kind, ExactDecimal.parse(amount), DECLARATION
            ),
        ),
        frozenset(),
    )


@pytest.mark.parametrize("kind", [PositionKind.CLAIM, PositionKind.PROPERTY])
def test_earlier_overlapping_steps_have_evidenced_paths(kind: PositionKind) -> None:
    steps = (
        step("3", "-4", kind, 2),
        step("1", "10", kind, 0),
        step("2", "-3", kind, 1),
    )
    result = order(steps, ())
    assert [s.identity for s in result.steps] == [
        steps[1].identity,
        steps[2].identity,
        steps[0].identity,
    ]
    assert {(d.before, d.after, d.kind) for d in result.dependencies} == {
        (steps[1].identity, steps[2].identity, ConstraintKind.EFFECTIVE_TIME),
        (steps[2].identity, steps[0].identity, ConstraintKind.EFFECTIVE_TIME),
    }
    assert not result.findings


def test_source_sequence_cannot_reverse_a_cost_transit_date() -> None:
    first, peer, later = (
        replace(
            seed,
            operation=OperationKind.TRANSFER,
            changes=(replace(seed.changes[0], cost_measured=True),),
        )
        for key, day in (("1", 0), ("2", 0), ("3", 1))
        for seed in (step(key, "1", PositionKind.CLAIM, day),)
    )
    sequenced = tuple(
        replace(
            item,
            source_sequence=SourceSequence(
                RecordId(ENTITY, RecordKind.SOURCE_RECORD, item.identity.value),
                SemanticKey("feed"),
                SemanticKey("transfers"),
                ordinal,
                ascending=True,
            ),
        )
        for ordinal, item in enumerate((peer, later, first))
    )
    result = order(tuple(reversed(sequenced)), ())
    assert result.steps == (sequenced[0],)
    assert {
        item.scope for item in result.findings if item.code == FindingCode.ORDER_CYCLE
    } == {first.identity, later.identity}


def test_causality_cannot_skip_a_date_only_frontier_after_utc_reversal() -> None:
    sale = step("1", "-2", PositionKind.PROPERTY, 0)
    timed_buy = step("2", "1", PositionKind.PROPERTY, 1)
    future_buy = step("3", "1", PositionKind.PROPERTY, 2)
    sale = replace(
        sale,
        time=TimeObservation(sale.when, "23:30", -120, None, Precision.MINUTE, None),
    )
    timed_buy = replace(
        timed_buy,
        time=TimeObservation(
            timed_buy.when, "00:15", 120, None, Precision.MINUTE, None
        ),
    )
    result = order(
        (sale, timed_buy, future_buy),
        (Dependency(future_buy.identity, sale.identity, ConstraintKind.CAUSALITY),),
    )
    assert result.steps == (timed_buy,)
    assert {
        item.scope for item in result.findings if item.code == FindingCode.ORDER_CYCLE
    } == {
        sale.identity,
        future_buy.identity,
    }


@pytest.mark.parametrize("amounts", [("-5", "2"), ("-5", "-8"), ("5", "8")])
def test_claim_debits_and_credits_are_collectively_commutative(
    amounts: tuple[str, str],
) -> None:
    steps = tuple(
        step(str(i), amount, PositionKind.CLAIM, 0)
        for i, amount in enumerate(amounts, 1)
    )
    result = order(tuple(reversed(steps)), ())
    assert result.steps == steps
    assert result.dependencies == ()
    assert result.commutativity[0].passed
    assert result.commutativity[0].proofs == (ProofKind.ADDITIVE,)


@pytest.mark.parametrize(
    ("opening", "code"), [("8", None), ("7", FindingCode.MISSING_ORDER)]
)
def test_property_proof_applies_all_reductions_before_any_additions(
    opening: str, code: FindingCode | None
) -> None:
    initial = step("1", opening, PositionKind.PROPERTY, 0)
    tied = (
        step("2", "-5", PositionKind.PROPERTY, 1),
        step("3", "100", PositionKind.PROPERTY, 1),
        step("4", "-3", PositionKind.PROPERTY, 1),
    )
    later = step("5", "1", PositionKind.PROPERTY, 2)
    result = order((initial, *tied, later), ())
    assert result.commutativity[0].passed == (code is None)
    assert result.commutativity[0].proofs == (ProofKind.NONNEGATIVE,)
    assert {f.code for f in result.findings} == ({code} if code else set())
    assert result.blocked == (
        frozenset(s.identity for s in (*tied, later)) if code else frozenset()
    )
    assert result.steps == ((initial,) if code else (initial, *tied, later))


def test_atomic_net_delta_and_disjoint_steps_do_not_invent_causality() -> None:
    initial = step("1", "5", PositionKind.PROPERTY, 0)
    other = replace(
        step("2", "-100", PositionKind.CLAIM, 0),
        changes=(
            QuantityChange(
                SemanticKey("other"),
                PositionKind.CLAIM,
                ExactDecimal.parse("-100"),
                DECLARATION,
            ),
        ),
    )
    result = order((other, initial), ())
    assert result.dependencies == ()
    assert result.commutativity[0].proofs == (ProofKind.DISJOINT,)
    assert not result.findings


def test_missing_order_does_not_block_an_unrelated_claim() -> None:
    purchase = step("1", "5", PositionKind.PROPERTY, 0)
    sale = step("2", "-5", PositionKind.PROPERTY, 0)
    independent = replace(
        step("3", "-10", PositionKind.CLAIM, 0),
        changes=(
            QuantityChange(
                SemanticKey("independent"),
                PositionKind.CLAIM,
                ExactDecimal.parse("-10"),
                DECLARATION,
            ),
        ),
    )
    result = order((purchase, sale, independent), ())
    assert result.steps == (independent,)
    assert result.blocked == frozenset((purchase.identity, sale.identity))


@pytest.mark.parametrize("clock", ["10:01", "10:00:00.000000000000000001"])
def test_actual_offset_instants_order_property_addition_before_reduction(
    clock: str,
) -> None:
    credit = replace(
        step("2", "5", PositionKind.PROPERTY, 0),
        time=TimeObservation(DAY, "10:00", 0, None, Precision.MINUTE, None),
    )
    debit = replace(
        step("1", "-5", PositionKind.PROPERTY, 0),
        time=TimeObservation(
            DAY,
            clock,
            0,
            None,
            Precision.MINUTE if clock == "10:01" else Precision.FRACTIONAL_SECOND,
            None if clock == "10:01" else 18,
        ),
    )
    result = order((debit, credit), ())
    assert result.steps == (credit, debit)
    assert result.dependencies == (
        Dependency(credit.identity, debit.identity, ConstraintKind.EFFECTIVE_TIME),
    )
    assert not result.findings


def test_unzoned_clock_does_not_authorize_property_order() -> None:
    credit = replace(
        step("2", "5", PositionKind.PROPERTY, 0),
        time=TimeObservation(DAY, "10:00", None, None, Precision.MINUTE, None),
    )
    debit = replace(
        step("1", "-5", PositionKind.PROPERTY, 0),
        time=TimeObservation(DAY, "10:01", None, None, Precision.MINUTE, None),
    )
    assert {f.code for f in order((credit, debit), ()).findings} == {
        FindingCode.MISSING_ORDER
    }


@pytest.mark.parametrize("separate_civil_days", [True, False])
def test_incomparable_credit_cannot_fund_a_debit_in_a_later_ready_batch(
    *,
    separate_civil_days: bool,
) -> None:
    credit = step("1", "5", PositionKind.PROPERTY, 0)
    debit = step("3", "-5", PositionKind.PROPERTY, int(separate_civil_days))
    if separate_civil_days:
        credit = replace(
            credit,
            time=TimeObservation(DAY, "23:00", -60, None, Precision.MINUTE, None),
        )
        debit = replace(
            debit,
            time=TimeObservation(debit.when, "00:00", 0, None, Precision.MINUTE, None),
        )
        result = order((credit, debit), ())
    else:
        prerequisite = replace(step("2", "0", PositionKind.CLAIM, 0), changes=())
        result = order(
            (credit, debit, prerequisite),
            (
                Dependency(
                    prerequisite.identity, debit.identity, ConstraintKind.CAUSALITY
                ),
            ),
        )
    assert debit.identity in result.blocked
    assert {f.code for f in result.findings} == {FindingCode.MISSING_ORDER}


def test_cycles_block_descendants_without_arbitrary_topological_fallback() -> None:
    first, second, later = (
        step(str(i), "1", PositionKind.CLAIM, i) for i in range(1, 4)
    )
    result = order(
        (first, second, later),
        (Dependency(second.identity, first.identity, ConstraintKind.CAUSALITY),),
    )
    assert result.steps == ()
    assert result.blocked == frozenset(s.identity for s in (first, second, later))
    assert {f.code for f in result.findings} == {FindingCode.ORDER_CYCLE}


def test_claim_movements_have_linear_evidence() -> None:
    count = 32
    steps = tuple(step(f"{i:x}", "-1", PositionKind.CLAIM, i) for i in range(count))
    result = order(tuple(reversed(steps)), ())
    assert result.steps == steps
    assert len(result.dependencies) == len(steps) - 1
    assert result.commutativity == ()
    tied = tuple(
        replace(s, when=DAY if i < count // 2 else DAY + timedelta(days=1))
        for i, s in enumerate(steps)
    )
    result = order(tied, ())
    assert len(result.dependencies) == 1
    assert sum(len(check.steps) for check in result.commutativity) == len(steps)

    invalid = tuple(
        replace(
            s, when=DAY, changes=(replace(s.changes[0], kind=PositionKind.PROPERTY),)
        )
        for s in steps
    )
    result = order(invalid, ())
    assert len(result.findings) == len(steps)
    assert {f.code for f in result.findings} == {FindingCode.PROPERTY_NEGATIVE}
    assert result.dependencies == ()
    assert len(result.commutativity) == 1
    assert not result.commutativity[0].passed
