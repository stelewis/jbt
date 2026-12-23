from datetime import date

import pytest

from jbt.checks.model import (
    ModelEvidence,
    ProjectedAssertion,
    ProjectedBalance,
    ProjectedPosition,
    ProjectedPosting,
    model_checks,
)
from jbt.checks.results import CheckKind, CheckStatus, Measurement, ScopeKind
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import EventState, LegKind


@pytest.mark.parametrize(
    ("posting_position", "status"),
    [
        ("cash", CheckStatus.NOT_EVALUABLE),
        ("other-account", CheckStatus.PASS),
    ],
)
def test_model_equation_cannot_ignore_an_undated_movement_in_its_scope(
    posting_position: str, status: CheckStatus
) -> None:
    account, commodity = SemanticKey("checking"), SemanticKey("USD")
    position = ProjectedPosition(SemanticKey("cash"), account, commodity)
    other_position = ProjectedPosition(
        SemanticKey("other-account"), SemanticKey("savings"), commodity
    )
    assertion = ProjectedAssertion(
        SemanticKey("closing"),
        account,
        ScopeKind.ACCOUNT_NET,
        Measurement.UNITS,
        date(2026, 2, 1),
        complete=True,
        positions=(position,),
        balances=(ProjectedBalance(None, commodity, ExactDecimal.parse("0")),),
        evaluable=True,
    )
    posting = ProjectedPosting(
        SemanticKey("undated"),
        SemanticKey(posting_position),
        commodity,
        ExactDecimal.parse("5"),
        EventState.RECOGNIZED,
        LegKind.POSITION,
        None,
        None,
    )
    (check,) = model_checks(
        ModelEvidence((assertion,), (posting,), (), (), (position, other_position)),
        frozenset({CheckKind.MODEL}),
    )
    assert check.status == status
    assert check.observed == (
        None if status == CheckStatus.NOT_EVALUABLE else ExactDecimal("0", 0, None)
    )


@pytest.mark.parametrize(
    ("measurement", "status"),
    [
        (Measurement.UNITS, CheckStatus.PASS),
        (Measurement.VALUE, CheckStatus.NOT_EVALUABLE),
    ],
)
def test_empty_complete_assertions_do_not_invent_valuation_support(
    measurement: Measurement, status: CheckStatus
) -> None:
    assertion = ProjectedAssertion(
        SemanticKey("empty"),
        SemanticKey("checking"),
        ScopeKind.ACCOUNT_NET,
        measurement,
        date(2026, 2, 1),
        complete=True,
        positions=(),
        balances=(),
        evaluable=True,
    )
    (check,) = model_checks(
        ModelEvidence((assertion,), (), (), ()), frozenset({CheckKind.MODEL})
    )
    assert check.status == status
    assert check.observed == (0 if measurement == Measurement.UNITS else None)


@pytest.mark.parametrize(
    ("supported", "status", "observed"),
    [
        (("first", "second"), CheckStatus.PASS, 2),
        (("first",), CheckStatus.FAIL, 1),
        (("first", "second", "first"), CheckStatus.FAIL, 1),
        (("first", "second", "unexpected"), CheckStatus.NOT_EVALUABLE, None),
    ],
)
def test_occurrence_accounting_requires_exactly_one_support_per_occurrence(
    supported: tuple[str, ...], status: CheckStatus, observed: int | None
) -> None:
    evidence = ModelEvidence(
        (),
        (),
        (SemanticKey("first"), SemanticKey("second")),
        tuple(SemanticKey(key) for key in supported),
    )
    (check,) = model_checks(evidence, frozenset({CheckKind.OCCURRENCE}))
    assert (check.status, check.expected, check.observed) == (status, 2, observed)


def test_occurrence_accounting_does_not_rescan_support_for_each_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = tuple(SemanticKey(f"occurrence-{index}") for index in range(128))
    comparisons = 0
    original_equal = SemanticKey.__eq__

    def counted_equal(left: SemanticKey, right: object) -> bool:
        nonlocal comparisons
        comparisons += 1
        return original_equal(left, right)

    monkeypatch.setattr(SemanticKey, "__eq__", counted_equal)
    evidence = ModelEvidence((), (), keys, keys)
    (check,) = model_checks(evidence, frozenset({CheckKind.OCCURRENCE}))
    assert check.status == CheckStatus.PASS
    assert comparisons <= 4 * len(keys)
