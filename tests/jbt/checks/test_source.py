from dataclasses import replace
from datetime import date

import pytest

from jbt.checks.results import CheckStatus, Measurement, ScopeKind
from jbt.checks.source import (
    AssertionKind,
    SourceInterval,
    SourceMovement,
    SourcePoint,
    source_checks,
)
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal


def test_each_source_equation_uses_only_its_own_movement_membership() -> None:
    scope, section = SemanticKey("feed"), SemanticKey("account")
    start, end = date(2026, 1, 1), date(2026, 2, 1)
    opening = SourcePoint(
        scope,
        section,
        "USD",
        start,
        ExactDecimal.parse("100"),
        SemanticKey("prior"),
        account=SemanticKey("checking"),
        basis=SemanticKey("ledger"),
        scope_kind=ScopeKind.ACCOUNT_NET,
        measurement=Measurement.UNITS,
        kind=AssertionKind.POINT,
        source_position_key=None,
    )
    closing = SourcePoint(
        scope,
        section,
        "USD",
        end,
        ExactDecimal.parse("90"),
        SemanticKey("closing"),
        account=SemanticKey("checking"),
        basis=SemanticKey("ledger"),
        scope_kind=ScopeKind.ACCOUNT_NET,
        measurement=Measurement.UNITS,
        kind=AssertionKind.POINT,
        source_position_key=None,
    )
    movements = tuple(
        SourceMovement(
            date(2026, 1, 10),
            "USD",
            ExactDecimal.parse("-5"),
            SemanticKey(key),
            recognized=True,
            source_position_key=None,
        )
        for key in ("A", "B")
    )
    intervals = tuple(
        SourceInterval(
            scope,
            section,
            start,
            end,
            SemanticKey(key),
            movements,
            (closing,),
            account=SemanticKey("checking"),
        )
        for key in ("first", "second")
    )
    assert [
        c.observed for c in source_checks(intervals, (opening, closing), unavailable=())
    ] == [ExactDecimal("90", 0, None), ExactDecimal("90", 0, None)]
    assert all(
        c.status == CheckStatus.PASS
        for c in source_checks(intervals, (opening, closing), unavailable=())
    )
    assert all(
        c.status == CheckStatus.NOT_EVALUABLE
        for c in source_checks(intervals, (closing,), unavailable=())
    )
    other = replace(movements[0], symbol="shares")
    mixed = replace(intervals[0], movements=(*movements, other))
    shares = replace(opening, symbol="shares", evidence=SemanticKey("prior-shares"))
    missing, cash = source_checks((mixed,), (opening, shares, closing), unavailable=())
    assert missing.status == CheckStatus.NOT_EVALUABLE
    assert cash.status == CheckStatus.PASS


@pytest.mark.parametrize(
    "difference", ["scope", "section", "basis", "kind", "scope_kind", "measurement"]
)
def test_other_stream_or_assertion_meaning_cannot_supply_opening(
    difference: str,
) -> None:
    opening = SourcePoint(
        SemanticKey("feed"),
        SemanticKey("section"),
        "USD",
        date(2026, 1, 1),
        ExactDecimal.parse("100"),
        SemanticKey("opening"),
        account=SemanticKey("checking"),
        basis=SemanticKey("ledger"),
        scope_kind=ScopeKind.ACCOUNT_NET,
        measurement=Measurement.UNITS,
        kind=AssertionKind.POINT,
        source_position_key=None,
    )
    closing = replace(
        opening,
        when=date(2026, 2, 1),
        amount=ExactDecimal.parse("95"),
        evidence=SemanticKey("closing"),
    )
    replacements = {
        "scope": replace(opening, scope=SemanticKey("other-feed")),
        "section": replace(opening, section=SemanticKey("other-section")),
        "basis": replace(opening, basis=SemanticKey("available")),
        "kind": replace(opening, kind=AssertionKind.CLOSING),
        "scope_kind": replace(opening, scope_kind=ScopeKind.POSITIONS),
        "measurement": replace(opening, measurement=Measurement.VALUE),
    }
    interval = SourceInterval(
        opening.scope,
        opening.section,
        opening.when,
        closing.when,
        SemanticKey("extract"),
        (
            SourceMovement(
                date(2026, 1, 10),
                "USD",
                ExactDecimal.parse("-5"),
                SemanticKey("movement"),
                recognized=True,
                source_position_key=None,
            ),
        ),
        (closing,),
        account=opening.account,
    )
    (check,) = source_checks(
        (interval,), (replacements[difference], closing), unavailable=()
    )
    assert check.status == CheckStatus.NOT_EVALUABLE


def test_extract_can_cover_points_strictly_inside_its_download_window() -> None:
    opening = SourcePoint(
        SemanticKey("feed"),
        SemanticKey("section"),
        "USD",
        date(2026, 1, 10),
        ExactDecimal.parse("100"),
        SemanticKey("opening"),
        account=SemanticKey("checking"),
        basis=SemanticKey("ledger"),
        scope_kind=ScopeKind.ACCOUNT_NET,
        measurement=Measurement.UNITS,
        kind=AssertionKind.POINT,
        source_position_key=None,
    )
    closing = replace(
        opening,
        when=date(2026, 1, 20),
        amount=ExactDecimal.parse("95"),
        evidence=SemanticKey("closing"),
    )
    movements = tuple(
        SourceMovement(
            when,
            "USD",
            ExactDecimal.parse(amount),
            SemanticKey(key),
            recognized=True,
            source_position_key=None,
        )
        for key, when, amount in (
            ("before", date(2026, 1, 9), "80"),
            ("at-opening", date(2026, 1, 10), "-3"),
            ("inside", date(2026, 1, 19), "-2"),
            ("at-closing", date(2026, 1, 20), "-8"),
        )
    )
    interval = SourceInterval(
        opening.scope,
        opening.section,
        date(2026, 1, 1),
        date(2026, 2, 1),
        SemanticKey("extract"),
        movements,
        (closing,),
        account=opening.account,
    )
    (check,) = source_checks((interval,), (opening, closing), unavailable=())
    assert check.status == CheckStatus.PASS
    assert check.observed == ExactDecimal("95", 0, None)
    assert {e.value for e in check.evidence} == {
        "opening",
        "closing",
        "at-opening",
        "inside",
    }


def test_source_position_points_do_not_net_other_same_commodity_positions() -> None:
    opening = SourcePoint(
        SemanticKey("feed"),
        SemanticKey("section"),
        "USD",
        date(2026, 1, 1),
        ExactDecimal.parse("100"),
        SemanticKey("opening"),
        account=SemanticKey("checking"),
        basis=SemanticKey("ledger"),
        scope_kind=ScopeKind.POSITIONS,
        measurement=Measurement.UNITS,
        kind=AssertionKind.POINT,
        source_position_key=SemanticKey("cash"),
    )
    closing = replace(
        opening,
        when=date(2026, 2, 1),
        amount=ExactDecimal.parse("95"),
        evidence=SemanticKey("closing"),
    )
    movements = tuple(
        SourceMovement(
            date(2026, 1, 10),
            "USD",
            ExactDecimal.parse(amount),
            SemanticKey(key),
            recognized=True,
            source_position_key=SemanticKey(key),
        )
        for key, amount in (("cash", "-5"), ("claim", "-100"))
    )
    interval = SourceInterval(
        opening.scope,
        opening.section,
        opening.when,
        closing.when,
        SemanticKey("extract"),
        movements,
        (closing,),
        account=opening.account,
    )
    (check,) = source_checks((interval,), (opening, closing), unavailable=())
    assert check.status == CheckStatus.PASS
    assert check.observed == ExactDecimal("95", 0, None)
    wrong_position = replace(opening, source_position_key=SemanticKey("claim"))
    (unavailable,) = source_checks(
        (interval,), (wrong_position, closing), unavailable=()
    )
    assert unavailable.status == CheckStatus.NOT_EVALUABLE
