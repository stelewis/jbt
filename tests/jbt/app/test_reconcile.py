from __future__ import annotations

from datetime import date
from pathlib import Path

from jbt.app.config import (
    AccountBasis,
    AccountConfig,
    AccountKind,
    OpeningConfig,
    ProjectConfig,
)
from jbt.app.extract import (
    ExtractedSource,
    ObservedBalance,
    active_balance_points,
    collect_observations,
    extract_bytes,
)
from jbt.app.reconcile import ReconciliationStatus, reconcile_balances
from jbt.app.vault import SourceEntry
from jbt.checks.results import CheckStatus
from jbt.checks.source import AssertionKind, evaluate_source_checks
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState, LegKind, ReviewState
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.model.events import Event, EventKind, Leg

_ENTITY = EntityId("household")


def _config(*, opening_date: date | None = date(2026, 1, 1)) -> ProjectConfig:
    opening = (
        OpeningConfig(
            when=opening_date,
            amount=ExactDecimal.parse("100"),
            currency=None,
        )
        if opening_date is not None
        else None
    )
    return ProjectConfig(
        entity=_ENTITY,
        default_currency="USD",
        timezone="Etc/UTC",
        beancount_start=None,
        vault_dir=Path("vault"),
        inbox_dir=None,
        accounts=(
            AccountConfig(
                key="checking",
                name="Checking",
                kind=AccountKind.CHECKING,
                currency="USD",
                basis=AccountBasis.POSTED,
                timezone="Etc/UTC",
                beancount=None,
                opened=None,
                closed=None,
                opening=opening,
                coverage=None,
                cash_currencies=(),
                opening_lots=(),
                beancount_holdings=None,
            ),
        ),
        categories=(),
        instruments=(),
        corporate_actions=(),
    )


def _event(key: str, when: date, amount: str) -> Event:
    occ = Occurrence(AuthoredAnchor(SemanticKey(key)), SemanticKey("test"))
    dates = tuple(
        when if role == TimeRole.POSTED.value else None for role in DATE_ROLES
    )
    return Event(
        identity=event_id(_ENTITY, occ),
        occurrence=occ,
        when=when,
        effective_role=TimeRole.POSTED,
        kind=EventKind.TRANSACTION,
        state=EventState.RECOGNIZED,
        review=ReviewState.REVIEWED,
        payee=None,
        narration=key,
        legs=(
            Leg(
                key=SemanticKey("position"),
                kind=LegKind.POSITION,
                commodity=SemanticKey("USD"),
                amount=ExactDecimal.parse(amount),
                account=SemanticKey("checking"),
                position=SemanticKey("checking:USD"),
                role=PostingRole.PRINCIPAL,
            ),
        ),
        support=(),
        declaration=None,
        dates=dates,
    )


def _bal(
    when: date,
    amount: str,
    *,
    kind: AssertionKind = AssertionKind.POINT,
    is_midnight: bool = False,
    source_ref: str = "stmt",
) -> ObservedBalance:
    return ObservedBalance(
        source_ref=source_ref,
        account="checking",
        commodity="USD",
        when=when,
        basis=AccountBasis.POSTED,
        kind=kind,
        amount=ExactDecimal.parse(amount),
        is_midnight=is_midnight,
    )


def test_observed_balance_boundary_and_horizon_semantics() -> None:
    closing = _bal(date(2026, 1, 31), "100", kind=AssertionKind.CLOSING)
    opening = _bal(date(2026, 2, 1), "100", kind=AssertionKind.OPENING)
    midnight = _bal(date(2026, 2, 1), "100", is_midnight=True)

    assert closing.boundary == date(2026, 2, 1)
    assert opening.boundary == date(2026, 2, 1)
    assert midnight.boundary == date(2026, 2, 1)
    assert all(
        p.within_horizon(date(2026, 1, 31)) for p in (closing, opening, midnight)
    )
    assert not opening.within_horizon(date(2026, 1, 30))


def test_reconcile_catches_offsetting_intermediate_errors_and_conflicts() -> None:
    cfg = _config()
    events = (
        _event("open", date(2026, 1, 1), "100"),
        _event("jan", date(2026, 1, 10), "-10"),
        _event("feb", date(2026, 2, 10), "-20"),
    )
    balances = (
        _bal(date(2026, 1, 31), "80", source_ref="jan"),
        _bal(date(2026, 2, 28), "70", source_ref="feb"),
        _bal(date(2026, 2, 28), "75", source_ref="feb-conflict"),
    )

    results = reconcile_balances(cfg, events, balances, date(2026, 2, 28))
    by_src = {r.source_ref: r for r in results}

    assert by_src["jan"].status == ReconciliationStatus.FAIL
    assert by_src["jan"].difference is not None
    assert format_decimal(by_src["jan"].difference) == "10"
    assert by_src["feb"].status == ReconciliationStatus.OK
    assert by_src["feb-conflict"].status == ReconciliationStatus.FAIL
    assert by_src["feb-conflict"].difference is not None
    assert format_decimal(by_src["feb-conflict"].difference) == "-5"


def test_opening_assertion_evaluates_before_same_day_movement_and_deduplicates() -> (
    None
):
    cfg = _config()
    events = (
        _event("open", date(2026, 1, 1), "100"),
        _event("same-day", date(2026, 1, 5), "-45"),
    )
    balances = (
        _bal(date(2026, 1, 4), "100.00", kind=AssertionKind.CLOSING, source_ref="s1"),
        _bal(date(2026, 1, 5), "100", kind=AssertionKind.OPENING, source_ref="s2"),
    )

    active = active_balance_points(cfg, balances, date(2026, 1, 10))
    assert len(active) == 1
    (res,) = reconcile_balances(cfg, events, balances, date(2026, 1, 10))
    assert res.status == ReconciliationStatus.OK
    assert res.observed == ExactDecimal("100", 0, None)

    (unverified,) = reconcile_balances(cfg, events, (), date(2026, 1, 10))
    assert unverified.status == ReconciliationStatus.UNVERIFIED


def _ofx_bytes(start: str, end: str, body: str, *, bal_amt: str, bal_dt: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<?OFX OFXHEADER="200" VERSION="220" SECURITY="NONE" '
        'OLDFILEUID="NONE" NEWFILEUID="NONE"?>\n'
        "<OFX><BANKMSGSRSV1><STMTTRNRS><TRNUID>1</TRNUID>"
        "<STATUS><CODE>0</CODE><SEVERITY>INFO</SEVERITY></STATUS>"
        "<STMTRS><CURDEF>USD</CURDEF>"
        "<BANKACCTFROM><BANKID>B</BANKID><ACCTID>A1</ACCTID>"
        "<ACCTTYPE>CHECKING</ACCTTYPE></BANKACCTFROM>"
        f"<BANKTRANLIST><DTSTART>{start}</DTSTART><DTEND>{end}</DTEND>"
        f"{body}</BANKTRANLIST>"
        f"<LEDGERBAL><BALAMT>{bal_amt}</BALAMT><DTASOF>{bal_dt}</DTASOF></LEDGERBAL>"
        "</STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"
    ).encode()


def _source(ref: str, sha_char: str, payload: bytes) -> ExtractedSource:
    ext = extract_bytes(payload, importer_name="ofx")
    sec_id = ext.sections[0].ref.section_id
    entry = SourceEntry(
        reference=ref,
        sha256=sha_char * 64,
        importer="ofx",
        original_name=f"{ref}.ofx",
        imported_at="2026-02-01T00:00:00Z",
        section_hints={},
        bindings={sec_id: "checking"},
    )
    return ExtractedSource(entry, ext)


def test_intra_extract_replace_and_delete_exclude_superseded_targets() -> None:
    prior = _source(
        "prior",
        "a",
        _ofx_bytes("20251201", "20260101", "", bal_amt="100.00", bal_dt="20251231"),
    )
    jan_body = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260105</DTPOSTED>"
        "<TRNAMT>-10.00</TRNAMT><FITID>orig-1</FITID><NAME>A</NAME></STMTTRN>"
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260106</DTPOSTED>"
        "<TRNAMT>-15.00</TRNAMT><FITID>rep-1</FITID><CORRECTFITID>orig-1</CORRECTFITID>"
        "<CORRECTACTION>REPLACE</CORRECTACTION><NAME>A</NAME></STMTTRN>"
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260107</DTPOSTED>"
        "<TRNAMT>-20.00</TRNAMT><FITID>orig-2</FITID><NAME>B</NAME></STMTTRN>"
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260108</DTPOSTED>"
        "<TRNAMT>-20.00</TRNAMT><FITID>del-2</FITID><CORRECTFITID>orig-2</CORRECTFITID>"
        "<CORRECTACTION>DELETE</CORRECTACTION><NAME>B</NAME></STMTTRN>"
    )
    jan = _source(
        "jan",
        "b",
        _ofx_bytes(
            "20260101", "20260201", jan_body, bal_amt="85.00", bal_dt="20260131"
        ),
    )
    collected = collect_observations(_config(), (prior, jan))
    outcomes = [
        c
        for c in evaluate_source_checks(
            collected.source_intervals, collected.source_points
        )
        if c.source_ref == "jan"
    ]
    assert len(outcomes) == 1
    assert outcomes[0].status == CheckStatus.PASS
    assert outcomes[0].observed == ExactDecimal("85", 0, None)


def test_cross_extract_revision_marks_source_check_not_evaluable() -> None:
    jan_body = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260110</DTPOSTED>"
        "<TRNAMT>-10.00</TRNAMT><FITID>orig-1</FITID><NAME>A</NAME></STMTTRN>"
    )
    # Feb revises orig-1 from Jan (-10 -> -15), so Feb balance is 85, not 90-15=75.
    feb_body = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260205</DTPOSTED>"
        "<TRNAMT>-15.00</TRNAMT><FITID>rev-1</FITID><CORRECTFITID>orig-1</CORRECTFITID>"
        "<CORRECTACTION>REPLACE</CORRECTACTION><NAME>A</NAME></STMTTRN>"
    )
    jan = _source(
        "jan",
        "a",
        _ofx_bytes(
            "20260101", "20260201", jan_body, bal_amt="90.00", bal_dt="20260131"
        ),
    )
    feb = _source(
        "feb",
        "b",
        _ofx_bytes(
            "20260201", "20260301", feb_body, bal_amt="85.00", bal_dt="20260228"
        ),
    )
    collected = collect_observations(_config(), (jan, feb))
    feb_outcomes = [
        c
        for c in evaluate_source_checks(
            collected.source_intervals, collected.source_points
        )
        if c.source_ref == "feb"
    ]
    assert len(feb_outcomes) == 1
    assert feb_outcomes[0].status == CheckStatus.NOT_EVALUABLE
    assert feb_outcomes[0].observed is None
