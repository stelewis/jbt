from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace

import pytest
from tests.jbt.runtime.test_table_checks import transfer_tables

from jbt.artifacts.documents import PriorSummary
from jbt.checks.results import Check, CheckKind, CheckStatus
from jbt.contracts.primitives import ContractError
from jbt.contracts.schemas.engine import validate_document
from jbt.contracts.schemas.publication import summary_artifact_schema
from jbt.contracts.values import document, objects
from jbt.domain.ids import SemanticKey
from jbt.domain.numbers import ExactDecimal
from jbt.model.booking.engine import book
from jbt.model.enrichment import resolve
from jbt.runtime.gating import check_findings
from jbt.runtime.outputs import ledger, summary
from jbt.runtime.project import ExtractInput, Project, read_project
from jbt.runtime.projection import project_resolution
from jbt.runtime.resolution import prepare
from jbt.runtime.table_checks import projected_account_checks

type Inputs = Callable[[dict], tuple[Project, tuple[ExtractInput, ...]]]


def test_dated_account_and_position_revisions_preserve_lifetime_and_coverage(
    project_document: dict,
    make_inputs: Inputs,
) -> None:
    project_document["configuration"]["as_of"] = "2026-02-10"
    for kind in ("account", "position"):
        first = next(
            d for d in project_document["declarations"] if d["payload"]["kind"] == kind
        )
        later = deepcopy(first)
        first["valid_to"] = later["valid_from"] = "2026-01-15"
        if kind == "account":
            later["payload"]["closed_date"] = "2026-01-31"
            later["valid_to"] = "2026-02-01"
        project_document["declarations"].append(later)
    project, extracts = make_inputs(project_document)
    prepared = prepare(project, extracts)
    tables = project_resolution(
        prepared, book(prepared.booking, resolve(prepared.inputs))
    )
    for claim in tables["statement_coverage"]:
        claim["is_complete"] = True
    checks = projected_account_checks(project, tables)
    assert all(check.status == CheckStatus.PASS for check in checks)
    assert len([check for check in checks if check.kind == CheckKind.COVERAGE]) == 2
    rendered = ledger(project, tables).decode()
    assert rendered.count("open Assets:Bank") == 1
    assert "2026-02-01 close Assets:Bank" in rendered
    assert "2026-01-15 close Assets:Bank" not in rendered


@pytest.mark.parametrize("complete", [False, True])
def test_summary_exposes_transit_across_month_end_without_external_flows(
    project_document: dict, *, complete: bool
) -> None:
    project_document["configuration"]["as_of"] = "2026-02-28"
    project = read_project(project_document)
    tables = transfer_tables()
    tables["fee_allocations"] = []
    tables["accounts"] = [
        {
            "account_id": key,
            "coverage_start_date": "2026-01-01",
            "opened_date": "2026-01-01",
        }
        for key in ("checking", "card", "transit")
    ]
    for transaction in tables["transactions"]:
        transaction.update(event_kind="transfer", review_state="reviewed")
    for posting in tables["postings"]:
        posting["account_id"] = posting["position_id"]
        posting["date_posted_mode"] = "inherit"
        posting["posting_role"] = "cash"
    if not complete:
        tables["links"] = []
        tables["postings"] = [
            p for p in tables["postings"] if p["txn_id"] == "departure"
        ]
    result = document(summary(project, tables, checks=[], baseline=None))
    validate_document(result, summary_artifact_schema())
    transit = objects(result["transit_balances"], "transit")
    assert [row["month"] for row in transit] == ["2026-01", "2026-02"]
    assert [document(row["closing"])["coefficient"] for row in transit] == [
        "10",
        "0" if complete else "10",
    ]
    assert result["category_flows"] == []
    assert result["uncategorized_work"] == []
    assert document(result["review"])["uncategorized_events"] == 0


def test_findings_preserve_unknown_separately_from_zero(
    project_document: dict, make_inputs: Inputs
) -> None:
    project, _ = make_inputs(project_document)
    check = Check(
        SemanticKey("source"),
        CheckKind.SOURCE,
        CheckStatus.NOT_EVALUABLE,
        ExactDecimal.parse("115.00"),
        None,
        SemanticKey("USD"),
        SemanticKey("bank"),
        (SemanticKey("evidence"),),
    )
    result, known = check_findings(project, (check, replace(check, observed=0)))
    assert result["observed"] == {
        "kind": "unavailable",
        "reason": "insufficient_evidence",
    }
    assert result["status"] == "not_evaluable"
    assert known["observed"] == {"kind": "integer", "value": 0}


def test_summary_and_real_ledger_show_independent_cash_equation(
    project_document: dict,
    make_inputs: Inputs,
) -> None:
    project, extracts = make_inputs(project_document)
    prepared = prepare(project, extracts)
    tables = project_resolution(
        prepared, book(prepared.booking, resolve(prepared.inputs))
    )
    rendered = document(summary(project, tables, checks=[], baseline=None))
    month = next(
        row
        for row in objects(rendered["monthly_quantities"], "months")
        if row["month"] == "2026-01"
    )
    assert document(month["opening"])["coefficient"] == "100"
    assert document(month["credits"])["coefficient"] == "20"
    assert document(month["debits"])["coefficient"] == "-5"
    assert document(month["closing"])["coefficient"] == "115"
    output = ledger(project, tables).decode()
    assert "2026-02-01 balance Assets:Bank 115 ~ 0 USD" in output
    assert "2026-01-01 balance Assets:Bank 100 ~ 0 USD" in output


def test_summary_compares_only_immediate_position_amounts_in_matching_units(
    project_document: dict,
    make_inputs: Inputs,
) -> None:
    project, extracts = make_inputs(project_document)
    prepared = prepare(project, extracts)
    tables = project_resolution(
        prepared, book(prepared.booking, resolve(prepared.inputs))
    )
    first = summary(project, tables, checks=[], baseline=None)
    (prior,) = objects(first["changes"], "changes")
    assert first["comparison_baseline"] is prior["before"] is prior["change"] is None
    prior["after"] = {"coefficient": "100", "scale": 0, "source_scale": None}
    first["changes"] = [prior, {**prior, "position_id": "closed"}]

    def compare(prior_report: dict) -> dict:
        return summary(
            project,
            tables,
            checks=[],
            baseline=PriorSummary.from_document("a" * 64, prior_report),
        )

    compared = compare(first)
    rows = {r["position_id"]: r for r in objects(compared["changes"], "changes")}
    assert document(rows[prior["position_id"]]["change"])["coefficient"] == "15"
    assert rows["closed"]["after"] is None
    assert document(rows["closed"]["change"])["coefficient"] == "-100"
    assert "closed" not in {
        r["position_id"] for r in objects(compare(compared)["changes"], "changes")
    }
    with pytest.raises(ContractError, match="incompatible_summary_entity"):
        compare({**first, "entity_id": "different"})
    with pytest.raises(ContractError, match="incompatible_summary_position"):
        compare({**first, "changes": [{**prior, "commodity_id": "different"}]})


def test_summary_carries_quantity_through_a_month_without_movements(
    project_document: dict,
    make_inputs: Inputs,
) -> None:
    project_document["configuration"]["as_of"] = "2026-02-28"
    project, extracts = make_inputs(project_document)
    prepared = prepare(project, extracts)
    tables = project_resolution(
        prepared, book(prepared.booking, resolve(prepared.inputs))
    )
    result = document(
        summary(
            project,
            tables,
            checks=[],
            baseline=None,
        )
    )
    months = objects(result["monthly_quantities"], "months")
    assert [month["month"] for month in months] == ["2026-01", "2026-02"]
    assert [
        document(months[1][key])["coefficient"]
        for key in ("opening", "credits", "debits", "closing")
    ] == [
        "115",
        "0",
        "0",
        "115",
    ]


def test_summary_does_not_inherit_explicitly_unknown_posting_date(
    project_document: dict,
    make_inputs: Inputs,
) -> None:
    project, extracts = make_inputs(project_document)
    prepared = prepare(project, extracts)
    tables = project_resolution(
        prepared, book(prepared.booking, resolve(prepared.inputs))
    )
    boundary = next(row for row in tables["postings"] if row["leg_kind"] == "boundary")
    boundary["date_posted_mode"] = "unknown"
    boundary["date_posted"] = None
    with pytest.raises(
        ContractError,
        match=f"summary_posting_date_required: {boundary['posting_id']}",
    ):
        summary(project, tables, checks=[], baseline=None)
