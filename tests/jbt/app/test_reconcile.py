from __future__ import annotations

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from jbt.app.build import build_project, load_project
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
    collect_observations,
)
from jbt.app.policies import extract_symbols
from jbt.app.reconcile import ReconciliationStatus, reconcile_balances
from jbt.app.vault import SourceEntry, save_sources
from jbt.checks.results import CheckStatus
from jbt.checks.source import AssertionKind, evaluate_source_checks
from jbt.domain.actions import ActionKind
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.inventory import PostingRole
from jbt.domain.numbers import ExactDecimal, format_decimal
from jbt.domain.quantity import EventState, LegKind, ReviewState
from jbt.domain.time import DATE_ROLES, TimeRole
from jbt.extraction import ExtractionError, extract
from jbt.importers.ofx import importer
from jbt.model.events import Event, EventKind, Leg
from jbt.observations.model import (
    BrokerMatch,
    CorporateAction,
    Price,
    Record,
    Transaction,
    civil_date,
)
from jbt.observations.model import Leg as ObservedLeg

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

    results = reconcile_balances(cfg, events[::-1], balances, date(2026, 2, 28))
    assert [r.source_ref for r in results] == ["jan", "feb", "feb-conflict"]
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
        replace(_event("pending", date(2026, 1, 5), "-8"), state=EventState.PENDING),
    )
    balances = (
        _bal(date(2026, 1, 4), "100.00", kind=AssertionKind.CLOSING, source_ref="s1"),
        _bal(date(2026, 1, 5), "100", kind=AssertionKind.OPENING, source_ref="s2"),
        _bal(date(2026, 1, 5), "55", kind=AssertionKind.CLOSING, source_ref="s3"),
    )

    res, close = reconcile_balances(cfg, events, balances, date(2026, 1, 10))
    assert res.status == ReconciliationStatus.OK
    assert res.source_ref == "s2"
    assert res.observed == ExactDecimal("100", 0, None)
    assert close.status == ReconciliationStatus.OK
    assert close.observed == ExactDecimal("55", 0, None)

    (unverified,) = reconcile_balances(cfg, events, (), date(2026, 1, 10))
    assert unverified.status == ReconciliationStatus.UNVERIFIED


def test_missing_required_date_blocks_only_the_affected_balance() -> None:
    day = date(2026, 1, 10)
    wrong_basis = replace(
        _event("trade", day, "5"),
        effective_role=TimeRole.TRADED,
        dates=tuple(
            day if role == TimeRole.TRADED.value else None for role in DATE_ROLES
        ),
    )
    eur = replace(_bal(day, "0"), commodity="EUR")
    other, affected = reconcile_balances(
        _config(), (wrong_basis,), (_bal(day, "0"), eur), day
    )
    assert other.commodity == "EUR"
    assert other.status == ReconciliationStatus.OK
    assert affected.status == ReconciliationStatus.FAIL
    assert affected.expected == ExactDecimal.parse("0")
    assert affected.observed is None
    assert affected.difference is None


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
    ext = extract(importer, payload)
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


def _statement() -> ExtractedSource:
    return _source(
        "jan",
        "a",
        _ofx_bytes("20260101", "20260201", "", bal_amt="100", bal_dt="20260115"),
    )


def test_unmapped_status_and_missing_posting_date_are_located() -> None:
    config = _config()
    item = _statement()
    section = item.extraction.sections[0].ref
    cash = ObservedLeg(
        "cash", PostingRole.CASH, "checking", "USD", ExactDecimal.parse("1")
    )
    trade = Transaction({"traded": "2026-01-05"}, {}, None, None, None, (cash,))
    posted = replace(trade, dates={"posted": "2026-01-05"}, status="unknown")
    undated_leg = replace(cash, date_overrides={"posted": None})
    for payload, code in (
        (trade, "missing_posted_date"),
        (posted, "unmapped_transaction_status"),
        (
            replace(posted, status=None, legs=(undated_leg,)),
            "unsupported_posted_leg_date",
        ),
    ):
        row = Record(
            section=section, locator="row-1", event="transaction", payload=payload
        )
        source = replace(item, extraction=replace(item.extraction, records=(row,)))
        with pytest.raises(ExtractionError, match=f"{code}: jan:row-1"):
            collect_observations(config, (source,), extract_symbols(config))


def test_broker_matches_reach_the_source_movement() -> None:
    config = _config()
    item = _statement()
    units = ExactDecimal.parse("2")
    sale = ObservedLeg(
        "shares",
        PostingRole.PRINCIPAL,
        "checking",
        "ABC",
        ExactDecimal.parse("-2"),
        broker_matches=(BrokerMatch("lot-b", units),),
    )
    row = Record(
        section=item.extraction.sections[0].ref,
        locator="test:sale",
        event="transaction",
        payload=Transaction({"posted": "2026-01-05"}, {}, None, None, None, (sale,)),
    )
    source = replace(item, extraction=replace(item.extraction, records=(row,)))
    collected = collect_observations(config, (source,), extract_symbols(config))
    (match,) = collected.movements[0].legs[0].matches
    assert (match.label, match.units) == ("lot-b", units)


def test_unsupported_action_blocks_instead_of_disappearing() -> None:
    config = _config()
    item = _statement()
    action = CorporateAction(
        time=civil_date(date(2026, 1, 5)),
        action_kind=ActionKind.SPLIT,
        commodity="EXMP",
        effective_date="2026-01-05",
        announcement_date=None,
        record_date=None,
        payment_date=None,
        status=None,
        effects=(),
    )
    row = Record(
        section=item.extraction.sections[0].ref,
        locator="split-1",
        event="action",
        payload=action,
    )
    source = replace(item, extraction=replace(item.extraction, records=(row,)))
    (issue,) = collect_observations(
        config, (source,), extract_symbols(config)
    ).unsupported
    assert (issue.source_ref, issue.locator, issue.family) == (
        "jan",
        "split-1",
        "action",
    )


def test_statement_and_price_horizons_and_scoped_symbols(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    item = _statement()
    save_sources(tmp_path, (item.entry,))
    config = tmp_path / "jbt.toml"
    declarations = (
        'entity = "household"\n[accounts.checking]\nkind = "checking"\n'
        '[instruments.fund]\naliases = [{scope = "ofx", token = "EXMP"}]\n'
    )
    config.write_text(declarations, encoding="utf-8")
    monkeypatch.setattr("jbt.app.build.extract_source", lambda *_: item)
    assert build_project(load_project(tmp_path), as_of=None).as_of == date(2026, 1, 31)

    day = date(2026, 2, 3)
    price = Price(
        civil_date(day),
        day.isoformat(),
        "EXMP",
        "USD",
        ExactDecimal.parse("4"),
        None,
        None,
    )
    row = Record(
        section=item.extraction.sections[0].ref,
        locator="quote",
        event="price",
        payload=price,
    )
    item = replace(
        item,
        extraction=replace(item.extraction, records=(*item.extraction.records, row)),
    )
    result = build_project(load_project(tmp_path), as_of=None)
    assert result.as_of == day
    assert result.prices[0].commodity == "fund"
    config.write_text(
        declarations + '[instruments.other]\naliases = ["EXMP"]\n', encoding="utf-8"
    )
    with pytest.raises(ExtractionError, match="symbol_scope_disagreement: jan:quote"):
        build_project(load_project(tmp_path), as_of=None)
    config.write_text(declarations.replace("EXMP", "USD"), encoding="utf-8")
    with pytest.raises(
        ExtractionError, match=r"symbol_scope_disagreement: jan:.*LEDGERBAL"
    ):
        build_project(load_project(tmp_path), as_of=None)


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
    config = _config()
    collected = collect_observations(config, (prior, jan), extract_symbols(config))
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


@pytest.mark.parametrize("correcting_id", ["rev-1", "orig-1"])
def test_cross_extract_revision_marks_source_check_not_evaluable(
    correcting_id: str,
) -> None:
    jan_body = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260110</DTPOSTED>"
        "<TRNAMT>-10.00</TRNAMT><FITID>orig-1</FITID><NAME>A</NAME></STMTTRN>"
    )
    # Feb revises orig-1 from Jan (-10 -> -15), so Feb balance is 85, not 90-15=75.
    feb_body = (
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260205</DTPOSTED>"
        f"<TRNAMT>-15.00</TRNAMT><FITID>{correcting_id}</FITID>"
        "<CORRECTFITID>orig-1</CORRECTFITID>"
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
    config = _config()
    collected = collect_observations(config, (jan, feb), extract_symbols(config))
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
