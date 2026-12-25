from dataclasses import replace
from datetime import date

import pytest

from jbt.checks.results import CheckStatus
from jbt.checks.source import (
    AssertionKind,
    SourceInterval,
    SourceMovement,
    SourcePoint,
    evaluate_source_checks,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.domain.time import TimeRole


def _point(
    *,
    when: date,
    boundary: date,
    amount: str,
    kind: AssertionKind = AssertionKind.POINT,
) -> SourcePoint:
    return SourcePoint(
        source_ref="stmt.ofx",
        scope=SemanticKey("feed"),
        section=SemanticKey("sec-1"),
        account=SemanticKey("checking"),
        symbol="USD",
        when=when,
        boundary=boundary,
        amount=ExactDecimal.parse(amount),
        basis=SemanticKey("ledger"),
        date_role=TimeRole.POSTED,
        kind=kind,
    )


def test_each_source_equation_uses_only_its_own_movement_membership() -> None:
    opening = _point(when=date(2026, 1, 31), boundary=date(2026, 2, 1), amount="100")
    closing = _point(when=date(2026, 2, 28), boundary=date(2026, 3, 1), amount="90")
    movements = (
        SourceMovement(date(2026, 2, 10), "USD", ExactDecimal.parse("-5")),
        SourceMovement(date(2026, 2, 10), "USD", ExactDecimal.parse("-5")),
    )
    good = SourceInterval(
        source_ref="feb-good.ofx",
        scope=opening.scope,
        section=opening.section,
        account=opening.account,
        start=date(2026, 2, 1),
        end=date(2026, 3, 1),
        date_role=TimeRole.POSTED,
        movements=movements,
        opening=(),
        closing=(closing,),
        has_unresolved_revisions=False,
    )
    corrupt = replace(good, source_ref="feb-corrupt.ofx", movements=(movements[0],))

    good_out, corrupt_out = evaluate_source_checks((good, corrupt), (opening, closing))
    assert good_out.status == CheckStatus.PASS
    assert good_out.observed == ExactDecimal("90", 0, None)
    assert good_out.difference == ExactDecimal("0", 0, None)

    assert corrupt_out.status == CheckStatus.FAIL
    assert corrupt_out.observed == ExactDecimal("95", 0, None)
    assert corrupt_out.difference == ExactDecimal("5", 0, None)

    (unavail,) = evaluate_source_checks((good,), (closing,))
    assert unavail.status == CheckStatus.NOT_EVALUABLE
    assert unavail.observed is None
    assert unavail.difference is None

    (unresolved,) = evaluate_source_checks(
        (replace(good, has_unresolved_revisions=True),), (opening, closing)
    )
    assert unresolved.status == CheckStatus.NOT_EVALUABLE
    assert unresolved.observed is None


@pytest.mark.parametrize(
    "difference", ["scope", "section", "basis", "date_role", "kind"]
)
def test_other_stream_or_assertion_meaning_cannot_supply_opening(
    difference: str,
) -> None:
    opening = _point(when=date(2026, 1, 1), boundary=date(2026, 1, 1), amount="100")
    closing = _point(when=date(2026, 2, 1), boundary=date(2026, 2, 1), amount="95")
    replacements = {
        "scope": replace(opening, scope=SemanticKey("other-feed")),
        "section": replace(opening, section=SemanticKey("other-section")),
        "basis": replace(opening, basis=SemanticKey("available")),
        "date_role": replace(opening, date_role=TimeRole.TRADED),
        "kind": replace(opening, kind=AssertionKind.CLOSING),
    }
    interval = SourceInterval(
        source_ref="jan.ofx",
        scope=opening.scope,
        section=opening.section,
        account=opening.account,
        start=opening.boundary,
        end=closing.boundary,
        date_role=TimeRole.POSTED,
        movements=(SourceMovement(date(2026, 1, 10), "USD", ExactDecimal.parse("-5")),),
        opening=(),
        closing=(closing,),
        has_unresolved_revisions=False,
    )
    (outcome,) = evaluate_source_checks(
        (interval,), (replacements[difference], closing)
    )
    assert outcome.status == CheckStatus.NOT_EVALUABLE


def test_opening_to_closing_and_half_open_movement_bounds() -> None:
    opening = replace(
        _point(
            when=date(2026, 1, 5),
            boundary=date(2026, 1, 5),
            amount="100",
            kind=AssertionKind.OPENING,
        ),
        basis=SemanticKey("trade-date"),
        date_role=TimeRole.TRADED,
    )
    closing = replace(
        _point(
            when=date(2026, 1, 12),
            boundary=date(2026, 1, 13),
            amount="114",
            kind=AssertionKind.CLOSING,
        ),
        basis=SemanticKey("trade-date"),
        date_role=TimeRole.TRADED,
    )
    movements = (
        SourceMovement(date(2026, 1, 4), "USD", ExactDecimal.parse("999")),
        SourceMovement(date(2026, 1, 5), "USD", ExactDecimal.parse("-45")),
        SourceMovement(date(2026, 1, 12), "USD", ExactDecimal.parse("59")),
        SourceMovement(date(2026, 1, 13), "USD", ExactDecimal.parse("777")),
    )
    interval = SourceInterval(
        source_ref="flex.xml",
        scope=opening.scope,
        section=opening.section,
        account=opening.account,
        start=date(2026, 1, 5),
        end=date(2026, 1, 13),
        date_role=TimeRole.TRADED,
        movements=movements,
        closing=(closing,),
        opening=(opening,),
        has_unresolved_revisions=False,
    )
    (outcome,) = evaluate_source_checks((interval,), (opening, closing))
    assert outcome.status == CheckStatus.PASS
    assert outcome.observed == ExactDecimal("114", 0, None)


def test_own_opening_is_not_masked_by_other_extract_opening() -> None:
    valid_open = replace(
        _point(
            when=date(2026, 1, 5),
            boundary=date(2026, 1, 5),
            amount="100",
            kind=AssertionKind.OPENING,
        ),
        source_ref="valid.xml",
        basis=SemanticKey("trade-date"),
        date_role=TimeRole.TRADED,
    )
    corrupt_open = replace(
        valid_open, source_ref="corrupt.xml", amount=ExactDecimal.parse("200")
    )
    closing = replace(
        _point(
            when=date(2026, 1, 12),
            boundary=date(2026, 1, 13),
            amount="90",
            kind=AssertionKind.CLOSING,
        ),
        basis=SemanticKey("trade-date"),
        date_role=TimeRole.TRADED,
    )
    movements = (SourceMovement(date(2026, 1, 6), "USD", ExactDecimal.parse("-10")),)
    valid_iv = SourceInterval(
        source_ref="valid.xml",
        scope=valid_open.scope,
        section=valid_open.section,
        account=valid_open.account,
        start=date(2026, 1, 5),
        end=date(2026, 1, 13),
        date_role=TimeRole.TRADED,
        movements=movements,
        opening=(valid_open,),
        closing=(closing,),
        has_unresolved_revisions=False,
    )
    corrupt_iv = replace(valid_iv, source_ref="corrupt.xml", opening=(corrupt_open,))

    valid_out, corrupt_out = evaluate_source_checks(
        (valid_iv, corrupt_iv), (valid_open, corrupt_open, closing)
    )
    assert valid_out.status == CheckStatus.PASS
    assert corrupt_out.status == CheckStatus.FAIL
    assert corrupt_out.difference == ExactDecimal("100", 0, None)
