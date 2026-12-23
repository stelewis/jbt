import json
import re
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.model_checks import projected_model_checks
from tests.integration.conformance.reader import replay_rows
from tests.integration.conformance.test_booking_processor import (
    _authored_project,
    _declare,
    _inventory_totals,
    _opening,
    _reductions,
    _run,
    _value,
    exact,
)

from jbt.artifacts.documents import PriorSummary
from jbt.artifacts.integrity import byte_digest
from jbt.checks.results import CheckKind, CheckStatus
from jbt.contracts.primitives import ContractError
from jbt.contracts.schemas.engine import validate_document
from jbt.contracts.schemas.publication import checks_artifact_schema
from jbt.contracts.values import document, objects, text
from jbt.domain.canonical import encode_json
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.extraction import ExtractionContext, ExtractionError
from jbt.extraction import extract as extract_wire
from jbt.importers.ibkr_flex import IbkrFlexImporter
from jbt.runtime.gating import authorize_outputs, check_findings, source_findings
from jbt.runtime.outputs import summary
from jbt.runtime.project import ExtractInput, read_project
from jbt.runtime.reconciliation import reconciliation_checks
from jbt.runtime.source_checks import retained_source_checks
from jbt.runtime.table_checks import coverage_roles, decode_model_evidence

if TYPE_CHECKING:
    from jbt.runtime.project import Project

pytestmark = pytest.mark.integration
_REPORTS = Path(__file__).parents[2] / "examples/brokerage"


def _wire(raw: bytes) -> bytes:
    result = extract_wire(
        IbkrFlexImporter(),
        raw,
        ExtractionContext("broker-feed", byte_digest(raw), "ibkr-activity-flex"),
    )
    return encode_json(result.value, integer_strings=False)


@pytest.fixture(scope="module")
def reports() -> tuple[bytes, ...]:
    return tuple(
        (_REPORTS / f"flex-{name}.xml").read_bytes()
        for name in ("opening", "activity", "overlap")
    )


def _pilot_inputs(raw: tuple[bytes, ...]) -> tuple[dict, tuple[bytes, ...]]:
    extracts = tuple(map(_wire, raw))
    initial = json.loads(extracts[0])
    (section,) = initial["source_scope"]["sections"]
    ending = next(
        row
        for row in initial["records"]
        if row["kind"] == "assertion" and row["payload"]["assertion_kind"] == "closing"
    )
    value, _, _ = _authored_project("capitalized", "FIFO", retain_source=False)
    value["sources"] = [byte_digest(document) for document in raw]
    declarations = {item["key"]: item["payload"] for item in value["declarations"]}
    declarations["bank"]["bindings"][0].update(
        source_scope_id="broker-feed", source_section=section["section_id"]
    )
    declarations["bank"]["coverage_basis_ids"] = ["trade-date"]
    scope = next(
        item["payload"]
        for item in value["declarations"]
        if item["payload"]["kind"] == "assertion_scope"
        and item["payload"]["account_id"] == "bank"
    )
    scope.update(
        coverage_basis="trade-date",
        scope_kind="account_net",
        selection="account_all",
        position_ids=[],
    )
    declarations["share-commodity"]["symbols"][0].update(
        symbol="conid:70001", source_scope_id="broker-feed"
    )
    (basis_template,) = value["registries"]["coverage_bases"]
    value["registries"]["coverage_bases"].append(
        {
            **basis_template,
            "basis_id": "trade-date",
            "date_role": "traded",
            "balance_view": "trade_date",
        }
    )
    _declare(
        value,
        "adopt-brokerage",
        "account_adoption",
        account_id="bank",
        start_date="2026-01-05",
        offset_category_id="equity",
        opening=[
            {
                "position_id": position,
                "source_record_id": ending["source_record_id"],
                "observation_key": observation,
            }
            for position, observation in (("cash", "USD"), ("shares", "conid:70001"))
        ],
    )
    opening = event_id(
        EntityId(value["entity_id"]),
        Occurrence(
            AuthoredAnchor(SemanticKey("adopt-brokerage")), SemanticKey("opening")
        ),
    ).value
    confirmation = byte_digest(b"synthetic confirmation")
    value["documents"] = [confirmation]
    _opening(
        value,
        opening,
        "shares",
        "shares",
        ({"kind": "document", "id": confirmation},),
        units="2",
        principal="20",
        acquired="2025-10-06",
        origin="prior-lot",
    )
    value["declarations"][-1]["payload"]["fees"] = [
        {
            "fee_key": "commission",
            "amount": {"amount": exact("2"), "commodity_id": "USD"},
            "treatment": "capitalized",
        }
    ]
    return value, extracts


def _inputs(project: Project, extracts: tuple[bytes, ...]) -> tuple[ExtractInput, ...]:
    return tuple(
        ExtractInput.from_bytes(selection, payload)
        for selection, payload in zip(project.sources, extracts, strict=True)
    )


def test_flex_overlap_reconciles_cash_and_shares_and_books_fifo(
    reports: tuple[bytes, ...],
) -> None:
    value, extracts = _pilot_inputs(reports)
    initial = json.loads(extracts[0])
    (section,) = initial["source_scope"]["sections"]
    end = section["evidence_parts"][0]["end"]
    assert (end["raw_value"], end["timestamp_date"]) == ("2026-01-04", "2026-01-05")
    (basis,) = (r["payload"] for r in initial["records"] if r["kind"] == "observation")
    assert basis["decimal_value"] == {
        "coefficient": "22",
        "scale": 0,
        "source_scale": 2,
    }
    project, model = _run(value, extracts)
    assert [f for f in model.book.resolution.findings if f.blocking] == []
    tables = model.tables
    (opening_txn,) = (
        row for row in tables["transactions"] if row["event_kind"] == "opening"
    )
    assert (opening_txn["date_traded"], opening_txn["date_posted"]) == (
        "2026-01-05",
        None,
    )
    assert {row["input_kind"] for row in tables["source_records"]} == {
        "brokerage_statement"
    }
    inputs = _inputs(project, extracts)
    source_checks = retained_source_checks(project, inputs)
    for payload in extracts[1:]:
        (closing,) = (
            row["source_record_id"]
            for row in json.loads(payload)["records"]
            if row["kind"] == "assertion"
            and row["payload"]["assertion_kind"] == "closing"
        )
        assert {
            c.key.value.split(":", 3)[-1]: c.status
            for c in source_checks
            if any(ref.value == closing for ref in c.evidence)
        } == {"USD": CheckStatus.PASS, "conid:70001": CheckStatus.PASS}
    model_checks = projected_model_checks(
        tables, frozenset({CheckKind.MODEL}), coverage_roles(project)
    )
    for day in ("2026-01-12", "2026-01-15"):
        (closing,) = (
            row["assertion_set_id"]
            for row in tables["balance_assertions"]
            if row["assertion_kind"] == "closing" and row["date"] == day
        )
        assert {
            c.commodity.value: c.status
            for c in model_checks
            if c.key.value.startswith(f"model:{closing}:") and c.commodity is not None
        } == {"USD": CheckStatus.PASS, "Q": CheckStatus.PASS}

    trades = [r for r in tables["transactions"] if r["event_kind"] == "transaction"]
    assert [
        (r["date_traded"], r["date_posted"])
        for r in sorted(trades, key=lambda r: str(r["date_traded"]))
    ] == [("2026-01-05", None), ("2026-01-12", None)]
    sale = next(r["txn_id"] for r in trades if r["date_traded"] == "2026-01-12")
    reductions, _ = _reductions(tables, text(sale, "sale transaction"))
    assert (
        sum(
            _value(r, "principal_delta") + _value(r, "capitalized_fee_delta")
            for r in reductions
        )
        == -37
    )
    assert sum(_value(r, "units_delta") for r in reductions) == -3
    replay = replay_rows(tables, entity=project.entity.value)
    assert _inventory_totals(replay, "shares") == (2, 30)
    report = summary(project, tables, checks=[], baseline=None)
    (cash,) = (
        row
        for row in objects(report["monthly_quantities"], "monthly quantities")
        if row["position_id"] == "cash" and row["month"] == "2026-01"
    )
    assert document(cash["closing"])["coefficient"] == "114"


@pytest.mark.parametrize("quantity_only", [False, True])
def test_flex_adoption_retains_units_without_lots_and_excludes_prior_trade(
    reports: tuple[bytes, ...], *, quantity_only: bool
) -> None:
    opening, activity, _ = reports
    buy = next(line for line in activity.splitlines() if b'tradeID="9201"' in line)
    historical_buy = (
        buy.replace(b"9201", b"9200")
        .replace(b"2026-01-05", b"2026-01-03")
        .replace(b"2026-01-06", b"2026-01-04")
    )
    opening = opening.replace(
        b"<Trades/>", b"<Trades>" + historical_buy + b"</Trades>"
    ).replace(b'startingCash="100.00"', b'startingCash="145.00"')
    raw = (opening,) if quantity_only else (opening, activity)
    value, extracts = _pilot_inputs(raw)
    value["declarations"].pop()
    value["documents"] = []
    if quantity_only:
        shares = next(
            item["payload"]
            for item in value["declarations"]
            if item["payload"].get("position_id") == "shares"
        )
        shares.update(
            measurement_kind="quantity",
            inventory_method="quantity",
            booking_declaration_id=None,
        )

    project, model = _run(value, extracts)
    tables = model.tables
    prior_trade = next(
        row["source_record_id"]
        for row in json.loads(extracts[0])["records"]
        if row["kind"] == "transaction"
    )
    assert (
        next(
            row["model_eligible"]
            for row in tables["source_records"]
            if row["source_record_id"] == prior_trade
        )
        is False
    )
    assert not any(
        row["source_record_id"] == prior_trade for row in tables["event_support"]
    )
    (opening_txn,) = (
        row["txn_id"]
        for row in tables["transactions"]
        if row["event_kind"] == "opening"
    )
    (share_opening,) = (
        row
        for row in tables["postings"]
        if row["position_id"] == "shares" and row["txn_id"] == opening_txn
    )
    assert _value(share_opening, "amount") == 2
    assert tables["opening_lots"] == []
    blocking = {f.code.value for f in model.book.resolution.findings if f.blocking}
    if quantity_only:
        assert blocking == set()
        assert tables["lots"] == []
    else:
        assert blocking == {"required_basis_unknown"}
        assert {row["date_traded"] for row in tables["transactions"]} == {"2026-01-05"}
        result = summary(project, tables, checks=[], baseline=None)
        (shares,) = (
            row
            for row in objects(result["monthly_quantities"], "monthly quantities")
            if row["position_id"] == "shares" and row["month"] == "2026-01"
        )
        assert document(shares["opening"])["coefficient"] == "2"
        assert document(shares["closing"])["coefficient"] == "5"


@pytest.mark.parametrize(
    ("issue", "code"),
    [
        ("lot-units", "opening_lots_missing_or_inconsistent"),
        ("wrong-boundary", "adoption_opening_point_unavailable_or_incompatible"),
    ],
)
def test_flex_opening_evidence_must_match_the_adopted_point(
    reports: tuple[bytes, ...], issue: str, code: str
) -> None:
    value, extracts = _pilot_inputs(reports[:1])
    if issue == "lot-units":
        value["declarations"][-1]["payload"]["units"] = exact("1")
    else:
        value["declarations"][-2]["payload"]["start_date"] = "2026-01-06"
    _, model = _run(value, extracts)
    assert {f.code.value for f in model.book.resolution.findings if f.blocking} == {
        code
    }
    assert not model.tables["transactions"]


def test_flex_adoption_does_not_infer_zero_for_an_unseeded_position(
    reports: tuple[bytes, ...],
) -> None:
    value, extracts = _pilot_inputs(reports[:2])
    value["declarations"].pop()
    value["declarations"][-1]["payload"]["opening"].pop()
    bank = next(
        item["payload"] for item in value["declarations"] if item["key"] == "bank"
    )
    bank["opened_date"] = "2024-12-01"
    bank["coverage_start_date"] = "2025-01-01"
    project, model = _run(value, extracts)
    assert {f.code.value for f in model.book.resolution.findings if f.blocking} == {
        "required_basis_unknown"
    }
    result = summary(project, model.tables, checks=[], baseline=None)
    periods = [
        r
        for r in objects(result["monthly_quantities"], "monthly quantities")
        if r["position_id"] == "shares"
    ]
    assert periods[0]["month"] == "2026-01"
    assert periods[0]["opening"] is None
    assert periods[0]["closing"] is None
    baseline = PriorSummary.from_document("0" * 64, result)
    compared = summary(project, model.tables, checks=[], baseline=baseline)
    (shares,) = (
        row
        for row in objects(compared["changes"], "changes")
        if row["position_id"] == "shares"
    )
    assert shares["opening_known"] is False
    assert shares["before"] is shares["after"] is shares["change"] is None
    assert {
        check.status
        for check in projected_model_checks(
            model.tables, frozenset({CheckKind.MODEL}), coverage_roles(project)
        )
        if check.key.value.endswith(":Q")
    } == {CheckStatus.NOT_EVALUABLE}


@pytest.mark.parametrize("pinned", [False, True])
def test_archive_backed_manual_opening_seeds_only_the_model(
    reports: tuple[bytes, ...], *, pinned: bool
) -> None:
    value, _ = _pilot_inputs(reports[:1])
    value["sources"] = []
    value["declarations"].pop()
    value["declarations"][-1]["payload"]["opening"] = [
        {
            "position_id": "cash",
            "amount": exact("75.32"),
            "accession_id": value["documents"][0],
        }
    ]
    if not pinned:
        value["documents"] = []
    _, model = _run(value, ())
    tables = model.tables
    assert not tables["source_records"]
    assert not tables["balance_assertions"]
    blocking = {f.code.value for f in model.book.resolution.findings if f.blocking}
    if pinned:
        (cash,) = (p for p in tables["postings"] if p["position_id"] == "cash")
        assert cash["date_traded"] == "2026-01-05"
        assert _value(cash, "amount") == Fraction("75.32")
        assert not blocking
    else:
        assert blocking == {"adoption_opening_point_unavailable_or_incompatible"}
        assert not tables["postings"]


def test_flex_overlap_cannot_hide_a_missing_holding(
    reports: tuple[bytes, ...],
) -> None:
    opening, activity, overlap = reports
    overlap = overlap.replace(b'conid="70001"', b'conid="70002"', 2)
    value, extracts = _pilot_inputs((opening, activity, overlap))
    project = read_project(value)
    inputs = _inputs(project, extracts)
    assert {
        c.key.value.rsplit(":", 1)[-1]: c.status
        for c in retained_source_checks(project, inputs)
        if c.status != CheckStatus.PASS
    } == {"closing-unavailable": CheckStatus.NOT_EVALUABLE}


def _selected_report(value: dict, extracts: tuple[bytes, ...]) -> str:
    (section,) = json.loads(extracts[0])["source_scope"]["sections"]
    section_id = section["section_id"]
    value["sources"] = [
        {"accession_id": accession, "sections": [section_id]}
        for accession in value["sources"]
    ]
    value["configuration"]["outputs"] = [{"sink": "tabular", "required_checks": []}]
    return section_id


def _report_targets(value: dict, section: str) -> list[dict]:
    prior, report, *_ = [row["accession_id"] for row in value["sources"]]
    return [
        {
            "id": f"{layer}-{position}",
            "kind": layer,
            "required": True,
            "account": "bank",
            "position": position,
            "commodity": commodity,
            "basis": "trade-date",
            "start": "2026-01-05",
            "end": "2026-01-13",
            "opening": {
                "accession_id": prior if position == "shares" else report,
                "section_id": section,
                "locator": "flex:balance/closing"
                if position == "shares"
                else "flex:balance/opening-cash",
            },
            "closing": {
                "accession_id": report,
                "section_id": section,
                "locator": "flex:balance/closing",
            },
            "movements": [
                {
                    "accession_id": report,
                    "section_id": section,
                    "part_key": "activity",
                }
            ],
        }
        for layer in ("source", "model")
        for position, commodity in (("cash", "USD"), ("shares", "Q"))
    ]


def test_required_flex_targets_use_one_report_and_gate_without_sink_policy(
    reports: tuple[bytes, ...],
) -> None:
    value, extracts = _pilot_inputs(reports)
    section = _selected_report(value, extracts)
    value["reconciliation"] = _report_targets(value, section)
    project, model = _run(value, extracts)
    inputs = _inputs(project, extracts)
    configuration = project.configuration
    source = source_findings(project, inputs, frozenset())
    evidence = decode_model_evidence(model.tables, coverage_roles(project))
    model_checks = check_findings(
        project, reconciliation_checks(project, inputs, model=evidence)
    )
    assert {row["check_id"]: row["status"] for row in (*source, *model_checks)} == {
        "reconciliation:source-cash": "pass",
        "reconciliation:source-shares": "pass",
        "reconciliation:model-cash": "pass",
        "reconciliation:model-shares": "pass",
    }
    validate_document({"schema_version": 1, "checks": source}, checks_artifact_schema())
    authorize_outputs(project, configuration, [*source, *model_checks])

    model_cash = value["reconciliation"][2]
    model_cash["opening"] = None
    anchored = read_project(value)
    cash, _ = reconciliation_checks(anchored, inputs, model=evidence)
    assert cash.status == CheckStatus.PASS

    shares = value["reconciliation"][1]
    shares["movements"].append(
        {**shares["movements"][0], "accession_id": value["sources"][2]["accession_id"]}
    )
    project = read_project(value)
    checks = source_findings(project, inputs, frozenset())
    assert [(row["check_id"], row["status"]) for row in checks] == [
        ("reconciliation:source-cash", "pass"),
        ("reconciliation:source-shares", "not_evaluable"),
    ]
    with pytest.raises(
        ContractError, match="required_reconciliation_failed: source-shares"
    ):
        authorize_outputs(project, configuration, [*checks, *model_checks])
    shares["required"] = False
    authorize_outputs(
        read_project(value),
        configuration,
        [*checks, *model_checks],
    )


def test_flex_requires_a_close_for_a_held_instrument_without_movements(
    reports: tuple[bytes, ...],
) -> None:
    prior, activity, _ = reports
    no_movement = re.sub(
        rb"<Trades>.*?</Trades>|<OpenPositions>.*?</OpenPositions>",
        lambda match: (
            b"<Trades/>" if match[0].startswith(b"<Trades>") else b"<OpenPositions/>"
        ),
        activity,
        flags=re.DOTALL,
    ).replace(b'endingCash="114.00"', b'endingCash="100.00"')
    value, extracts = _pilot_inputs((prior, no_movement, activity))
    value["reconciliation"] = _report_targets(value, _selected_report(value, extracts))
    project = read_project(value)
    inputs = _inputs(project, extracts)
    assert any(
        check.key.value.endswith(":conid:70001:closing-unavailable")
        and check.status == CheckStatus.NOT_EVALUABLE
        for check in retained_source_checks(project, inputs)
    )
    cash, shares = reconciliation_checks(project, inputs)
    assert cash.status == CheckStatus.PASS
    assert shares.status == CheckStatus.NOT_EVALUABLE
    assert shares.expected == "reconciliation_closing_missing"
    value["reconciliation"][1]["closing"]["accession_id"] = value["sources"][2][
        "accession_id"
    ]
    swapped = read_project(value)
    assert reconciliation_checks(swapped, inputs)[1].expected == (
        "reconciliation_bundled_report"
    )


def test_flex_revision_is_retained_without_claiming_reconciled_activity(
    reports: tuple[bytes, ...],
) -> None:
    opening, activity, _ = reports
    revised = activity.replace(
        b'notes="C" origTradeID=""', b'notes="Co" origTradeID="9200"'
    )
    value, extracts = _pilot_inputs((opening, revised))
    result = json.loads(extracts[1])
    (gap,) = result["unsupported_content"]
    trade = next(
        r
        for r in result["records"]
        if r["kind"] == "transaction" and r["record_locator"] == gap["record_locator"]
    )
    assert trade["source_correction"]["target_source_key"] == "9200"
    assert trade["source_correction"]["action"] == "replace"
    assert trade["payload"]["legs"] == []
    project, model = _run(value, extracts)
    assert any(f.blocking for f in model.book.resolution.findings)
    inputs = _inputs(project, extracts)
    checks = retained_source_checks(project, inputs)
    assert sorted(c.status for c in checks) == [
        CheckStatus.NOT_EVALUABLE,
        CheckStatus.PASS,
    ]
    (check,) = (c for c in checks if c.status == CheckStatus.NOT_EVALUABLE)
    assert [item.value for item in check.evidence] == [trade["source_record_id"]]


@pytest.mark.parametrize(
    ("before", "after", "observation"),
    [
        (b'buySell="SELL"', b'buySell="SELL (Ca.)"', "source.buysell"),
        (
            b'transactionType="ExchTrade" buySell="SELL"',
            b'transactionType="TradeCorrect" buySell="SELL"',
            "source.transactiontype",
        ),
        (
            b'notes="C"',
            b'notes="C" origTradeDate="2026-01-12"',
            "source.origtradedate",
        ),
    ],
)
def test_flex_unsupported_revision_markers_fail_closed(
    reports: tuple[bytes, ...], before: bytes, after: bytes, observation: str
) -> None:
    activity = reports[1].replace(before, after)
    extract = json.loads(_wire(activity))
    (gap,) = extract["unsupported_content"]
    row = next(
        r for r in extract["records"] if r["record_locator"] == gap["record_locator"]
    )
    assert row["payload"]["legs"] == []
    assert row["source_correction"] is None
    assert any(
        r["payload"].get("subject_source_record_id") == row["source_record_id"]
        and r["payload"]["field_name"] == observation
        for r in extract["records"]
    )


@pytest.mark.parametrize(
    ("field", "code"),
    [
        (b"<Trades/>", "flex_section_required_once"),
        (b' ibCommission="0.00"', "flex_required_field"),
    ],
)
def test_flex_missing_evidence_is_not_empty_or_zero(field: bytes, code: str) -> None:
    name = "opening" if field == b"<Trades/>" else "activity"
    raw = (_REPORTS / f"flex-{name}.xml").read_bytes()
    assert field in raw
    with pytest.raises(ExtractionError, match=code):
        _wire(raw.replace(field, b"", 1))


def test_flex_option_is_not_processed_as_an_equity_trade(
    reports: tuple[bytes, ...],
) -> None:
    _, activity, _ = reports
    with pytest.raises(ExtractionError, match="flex_account_currency_or_asset"):
        _wire(activity.replace(b'assetCategory="STK"', b'assetCategory="OPT"', 1))


def test_flex_reinvestment_is_not_processed_as_an_equity_trade(
    reports: tuple[bytes, ...],
) -> None:
    _, activity, _ = reports
    with pytest.raises(ExtractionError, match="flex_dividend_reinvestment"):
        _wire(activity.replace(b'notes="O"', b'notes="O;R"', 1))


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        (b'openCloseIndicator="C"', b"", "flex_trade_side"),
        (
            b'openCloseIndicator="C"',
            b'openCloseIndicator="C" notes="O"',
            "flex_trade_side",
        ),
        (
            b'ibCommissionCurrency="EUR"',
            b'ibCommissionCurrency="USD"',
            "flex_trade_components",
        ),
        (b'side="Short"', b'side="Long"', "flex_position_summary"),
        (b'currency="BASE_SUMMARY"', b'currency="USD"', "flex_currency"),
    ],
)
def test_flex_portfolio_requires_unambiguous_evidence(
    before: bytes, after: bytes, code: str
) -> None:
    report = (_REPORTS / "flex-portfolio-activity.xml").read_bytes()
    with pytest.raises(ExtractionError, match=code):
        _wire(report.replace(before, after))


@pytest.mark.parametrize(
    ("before", "after", "code"),
    [
        (rb"<CashTransactions>.*?</CashTransactions>", b"", "flex_cash_total_mismatch"),
        (rb'amount="12"', b'amount="12.01"', "flex_cash_total_mismatch"),
        (rb' dividends="12"', b"", "flex_cash_total_missing"),
        (rb' withdrawals="-5"', b' withdrawals="-4"', "flex_cash_total_mismatch"),
        (
            rb'currency="EUR" transactionID="9912"',
            b'currency="GBP" transactionID="9912"',
            "flex_cash_scope",
        ),
        (rb' transactionID="9912"', b"", "flex_required_field"),
        (
            rb'type="Dividends"',
            b'type="Payment In Lieu Of Dividends"',
            "flex_cash_type",
        ),
        (
            rb'type="Withholding Tax"',
            b'type="Withholding Tax" code="Adj"',
            "flex_cash_revision",
        ),
        (rb'dateTime="20260112"', b'dateTime="20260113"', "flex_cash_period"),
        (rb'endingCash="135"', b'endingCash="635"', "flex_cash_roll_forward"),
    ],
)
def test_flex_cash_rejects_missing_or_inconsistent_evidence(
    before: bytes, after: bytes, code: str
) -> None:
    report = (_REPORTS / "flex-portfolio-activity.xml").read_bytes()
    with pytest.raises(ExtractionError, match=code):
        _wire(re.sub(before, after, report, count=1, flags=re.DOTALL))


def test_flex_rejects_duplicate_cash_ids_within_one_report() -> None:
    report = (_REPORTS / "flex-portfolio-activity.xml").read_bytes()
    with pytest.raises(
        ContractError, match=r"metadata_unique: extraction\.source_keys"
    ):
        _wire(report.replace(b'transactionID="9912"', b'transactionID="9913"'))


def test_flex_repeated_trade_revision_keeps_its_own_observations() -> None:
    report = (_REPORTS / "flex-portfolio-activity.xml").read_bytes()
    fill = next(line for line in report.splitlines() if b'tradeID="9203"' in line)
    revision = fill.replace(
        b'transactionType="ExchTrade"',
        b'transactionType="TradeCorrect" origTradeID="9203"',
    )
    extraction = json.loads(_wire(report.replace(fill, fill + b"\n" + revision)))
    (gap,) = extraction["unsupported_content"]
    records = extraction["records"]
    row = next(r for r in records if r["record_locator"] == gap["record_locator"])
    assert row["external_record_id"] == "9203"
    assert (
        row["source_key"]
        is row["source_key_domain"]
        is row["source_correction"]
        is None
    )
    assert {
        r["source_key_domain"]
        for r in records
        if r["kind"] == "transaction" and r["source_key"] == "9203"
    } == {"ibkr-trade-id", "ibkr-cash-transaction-id"}
    assert any(
        r["payload"].get("subject_source_record_id") == row["source_record_id"]
        and r["payload"]["field_name"] == "source.origtradeid"
        and r["payload"]["text_value"] == "9203"
        for r in records
    )
