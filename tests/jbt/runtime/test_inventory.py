"""Cash migration oracles: financial values are hand-calculated, not booked."""

import hashlib
import json
from copy import deepcopy
from dataclasses import replace
from pathlib import Path

import pytest
from tests.integration.conformance.reader import check_assertions
from tests.jbt.artifacts.snapshot_inputs import validate_projection
from tests.jbt.model.test_links import _decision, _transfer
from tests.jbt.model.test_resolution import history, run, source

from jbt.domain.canonical import encode_json
from jbt.domain.decisions import (
    DecisionKind,
    LegReviewRef,
    ReviewBasisRef,
    SplitBody,
    SplitChild,
)
from jbt.domain.identity import child_id
from jbt.domain.ids import RecordKind, SemanticKey
from jbt.domain.inventory import MeasurementKind
from jbt.domain.journal import JournalEntry, JournalOperation, encode_entry
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import LegKind
from jbt.model.booking.engine import book
from jbt.model.corrections import fold
from jbt.model.enrichment import resolve
from jbt.model.findings import FindingCode
from jbt.model.links import fold as link_fold
from jbt.model.review import Decision, targets
from jbt.runtime.inventory import commutativity_results
from jbt.runtime.projection import project_resolution
from jbt.runtime.resolution import prepare

BASELINE = Path(__file__).with_name("fixtures_synthetic") / "cash-booking-before.json"
CASES = ("bank", "card", "categorized", "split", "fx", "transfer")


def cash_case(case: str) -> tuple[dict, tuple[bytes, ...]]:
    raw = source(
        bank=(("purchase", "20260112", -5),) if case != "card" else (),
        card=(("purchase", "20260112", -5),) if case == "card" else (),
        bank_balance=100 if case == "card" else 95,
        card_balance=-5 if case == "card" else 0,
    )
    if case == "fx":
        raw = raw.replace(
            b"</STMTTRN>",
            b"<ORIGCURRENCY><CURRATE>1.2500</CURRATE><CURSYM>EUR</CURSYM>"
            b"</ORIGCURRENCY></STMTTRN>",
        )
    value, extracts = history((raw,))
    if case == "fx":
        euro = deepcopy(next(d for d in value["declarations"] if d["key"] == "usd"))
        euro["key"] = "eur"
        euro["payload"].update(commodity_id="EUR", name="EUR")
        euro["payload"]["symbols"][0].update(symbol_id="eur-symbol", symbol="EUR")
        value["declarations"].append(euro)
        value["registries"]["observation_fields"].extend(
            {
                "field_name": f"source.origcurrency.{field}",
                "value_type": "text",
                "units": "none",
                "payload_schema": None,
            }
            for field in ("currate", "cursym")
        )
    if case in {"categorized", "split", "transfer"}:
        # Authored keyed legs isolate booking from the already-proved split/link folds.
        value["sources"] = []
        extracts = ()
        fact = next(d for d in value["declarations"] if d["key"] == "initial-cash")
        fact["payload"]["evidence"] = []
        record = fact["payload"]["record"]
        record.update(event_kind="transaction", date_posted="2026-01-12")
        position, boundary = record["legs"]
        position["amount"] = {"coefficient": "-5", "scale": 0, "source_scale": 2}
        boundary["amount"] = {"coefficient": "5", "scale": 0, "source_scale": None}
        boundary["category_id"] = "expense"
        if case == "split":
            boundary["amount"]["coefficient"] = "2"
            other = deepcopy(boundary)
            other.update(posting_key="other-expense", category_id=None)
            other["amount"]["coefficient"] = "3"
            record["legs"].append(other)
        if case == "transfer":
            boundary.update(
                leg_kind="position",
                account_id="card",
                position_id="card-cash",
                category_id=None,
                posting_role="cash",
            )
        value["declarations"] = [
            d for d in value["declarations"] if d["key"] != "card-initial-cash"
        ]
    return value, extracts


def migration_fingerprints(tables: dict) -> dict[str, str]:
    result = {}
    for name, source_rows in tables.items():
        if name == "book_step_dependencies":
            continue
        rows = deepcopy(source_rows)
        for row in rows:
            if name == "posting_weights":
                row.pop("weight_kind")
            if name == "book_steps":
                row.pop("sequence")
        if name == "book_steps":
            rows.sort(
                key=lambda row: (
                    row["effective_date"],
                    row["operation_kind"] != "opening",
                    row["txn_id"],
                )
            )
        if name == "provenance":
            rows = [r for r in rows if r["record_kind"] != "book_step_dependencies"]
        result[name] = hashlib.sha256(
            encode_json(rows, integer_strings=False)
        ).hexdigest()
    return result


@pytest.mark.parametrize("case", CASES)
def test_cash_booking_preserves_every_unrevised_published_field(case: str) -> None:
    project, _, _, tables = run(*cash_case(case))
    validate_projection(project, tables)
    before = json.loads(BASELINE.read_text())[case]
    assert migration_fingerprints(tables) == before
    postings = [
        p
        for p in tables["postings"]
        if p["amount_coefficient"] in {"-5", "5", "2", "3"}
    ]
    assert {p["amount_coefficient"] for p in postings} == (
        {"-5", "2", "3"} if case == "split" else {"-5", "5"}
    )
    if case in {"bank", "card", "fx"}:
        assert all(
            c.status == "pass"
            for c in check_assertions(
                tables, entity="invented-owner", date_roles={"posted": "posted"}
            )
        )


def test_book_step_retains_the_effective_clock_used_for_precedence() -> None:
    raw = source(
        bank=(("purchase", "20260112103000.125[0:GMT]", -5),),
        card=(),
        bank_balance=95,
        card_balance=0,
    )
    project, _, _, tables = run(*history((raw,)))
    validate_projection(project, tables)
    step = next(s for s in tables["book_steps"] if s["operation_kind"] == "quantity")
    assert (
        step["effective_date"],
        step["timestamp_date"],
        step["timestamp_local"],
        step["timestamp_offset_minutes"],
        step["timestamp_fraction_digits"],
    ) == ("2026-01-12", "2026-01-12", "10:30:00.125", 0, 3)


def test_weight_classification_uses_the_same_category_revision_as_publication() -> None:
    value, extracts = cash_case("categorized")
    category = next(d for d in value["declarations"] if d["key"] == "expense")
    category["valid_to"] = "2027-01-01"
    future = deepcopy(category)
    future.update(valid_from="2027-01-01", valid_to=None)
    future["payload"]["category_type"] = "income"
    value["declarations"].append(future)
    _, _, _, tables = run(value, extracts)
    assert (
        next(
            row["weight_kind"]
            for row in tables["posting_weights"]
            if row["amount_coefficient"] == "5"
        )
        == "expense"
    )


@pytest.mark.parametrize("case", CASES)
def test_cash_weights_are_role_specific_with_unchanged_accounting_amounts(
    case: str,
) -> None:
    _, _, _, tables = run(*cash_case(case))
    postings = {row["posting_id"]: row for row in tables["postings"]}
    actual = {
        (
            postings[w["posting_id"]]["position_id"],
            postings[w["posting_id"]]["category_id"],
            w["amount_coefficient"],
            w["weight_kind"],
        )
        for w in tables["posting_weights"]
        if w["amount_coefficient"] in {"-5", "5", "2", "3"}
    }
    expected = {
        ("cash", None, "-5", "consideration"),
        (None, "expense", "5", "expense"),
    }
    if case == "card":
        expected = {
            ("card-cash", None, "-5", "consideration"),
            (None, "expense", "5", "expense"),
        }
    if case == "split":
        expected = {
            ("cash", None, "-5", "consideration"),
            (None, "expense", "2", "expense"),
            (None, None, "3", "principal"),
        }
    if case == "transfer":
        expected = {
            ("cash", None, "-5", "consideration"),
            ("card-cash", None, "5", "consideration"),
        }
    assert actual == expected


def native_case(case: str) -> tuple:

    raw = source(
        bank=(("departure", "20260131", -5),),
        card=(("arrival", "20260201", 5),) if case == "linked-transfer" else (),
        bank_balance=95,
        card_balance=5 if case == "linked-transfer" else 0,
    )
    value, extracts = history((raw,))
    if case == "linked-transfer":
        account = deepcopy(next(d for d in value["declarations"] if d["key"] == "bank"))
        account["key"] = "internal"
        account["payload"].update(
            account_id="internal",
            statements_expected=False,
            statement_cadence=None,
            coverage_start_date=None,
            period_rule="none",
            expected_periods=[],
            coverage_basis_ids=[],
            bindings=[],
        )
        position = deepcopy(
            next(d for d in value["declarations"] if d["key"] == "cash")
        )
        position["key"] = "transit"
        position["payload"].update(
            position_id="transit",
            account_id="internal",
            purpose="in_transit",
            bindings=[],
        )
        value["declarations"].extend((account, position))
    project, extracts, _, _ = run(value, extracts)
    prepared = prepare(project, extracts)
    resolved = resolve(prepared.inputs)
    outgoing = next(
        e
        for e in resolved.events
        if e.declaration is None and e.legs[0].amount.coefficient == "-5"
    )
    if case == "linked-transfer":
        incoming = next(
            e
            for e in resolved.events
            if e.declaration is None and e.legs[0].amount.coefficient == "5"
        )
        decision = _decision(_transfer((outgoing,), (incoming,)), resolved)
        resolved = link_fold(prepared.inputs, resolved, (decision,), ()).resolution
    else:
        boundary = next(leg for leg in outgoing.legs if leg.kind == LegKind.BOUNDARY)
        posting = child_id(outgoing.identity, RecordKind.LEG, boundary.key)
        expected = next(
            t
            for t in targets(resolved)
            if t.reference.table.value == "review_legs"
            and t.reference.key == (posting.value,)
        )
        body = SplitBody(
            project.entity,
            ReviewBasisRef("a" * 64, "b" * 64),
            LegReviewRef(posting),
            (
                SplitChild(SemanticKey("goods"), ExactDecimal.parse("2")),
                SplitChild(SemanticKey("service"), ExactDecimal.parse("3")),
            ),
        )
        entry = JournalEntry(
            1,
            None,
            project.entity,
            SemanticKey("allocate"),
            DecisionKind.SPLIT,
            JournalOperation.RECORD,
            None,
            "a" * 64,
            "Synthetic split",
            "c" * 64,
        )
        decision = Decision(entry, body, expected)
        resolved = fold(prepared.inputs, resolved, (decision,)).resolution
    entry = decision.entry
    prepared.rows.add(
        "declarations",
        {
            "declaration_id": entry.revision_id.value,
            "declaration_key": entry.key.value,
            "declaration_kind": entry.kind.value,
            "revision_digest": entry.revision_id.value,
            "document_path": "journal/entries/0000000000000000001.json",
            "document_locator": "journal:1",
            "payload_json": encode_entry(entry).decode().strip(),
            "valid_from": None,
            "valid_to": None,
        },
        evidence=None,
    )
    return project, prepared, resolved


@pytest.mark.parametrize("case", ["linked-transfer", "corrected-split"])
def test_real_link_and_split_folds_preserve_cash_projection_contract(case: str) -> None:

    project, prepared, resolved = native_case(case)
    booked = book(prepared.booking, resolved)
    assert not any(f.blocking for f in booked.resolution.findings)
    tables = project_resolution(prepared, booked)
    validate_projection(project, tables)
    assert migration_fingerprints(tables) == json.loads(BASELINE.read_text())[case]
    assert all(
        c["status"] == "pass" for c in commutativity_results(booked, project.entity)
    )
    if case == "linked-transfer":
        assert {
            p["amount_coefficient"]
            for p in tables["postings"]
            if p["position_id"] == "transit"
        } == {"5", "-5"}
        assert any(
            d["constraint_kind"] == "causality"
            for d in tables["book_step_dependencies"]
        )
        assert {
            w["weight_kind"]
            for w in tables["posting_weights"]
            if w["amount_coefficient"] in {"5", "-5"}
        } == {"consideration"}
    else:
        assert {
            (w["amount_coefficient"], w["weight_kind"])
            for w in tables["posting_weights"]
            if w["amount_coefficient"] in {"2", "3"}
        } == {("2", "expense"), ("3", "expense")}


def test_unbookable_transfer_departure_also_blocks_its_arrival() -> None:
    _, prepared, resolved = native_case("linked-transfer")
    policies = tuple(
        replace(policy, measurement=MeasurementKind.COST)
        if policy.position == SemanticKey("cash")
        else policy
        for policy in prepared.booking.positions
    )
    booked = book(replace(prepared.booking, positions=policies), resolved)
    outgoing, incoming = (
        next(
            step
            for step in booked.ordering.descriptors
            if any(
                leg.position == SemanticKey(position)
                for event in resolved.events
                if event.identity == step.event and event.declaration is None
                for leg in event.legs
            )
        )
        for position in ("cash", "card-cash")
    )
    assert {outgoing.identity, incoming.identity} <= booked.ordering.blocked
    assert {f.code for f in booked.resolution.findings if f.blocking} == {
        FindingCode.BOOKING_POLICY
    }
