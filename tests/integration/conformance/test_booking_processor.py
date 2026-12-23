import json
from copy import deepcopy
from datetime import date
from fractions import Fraction
from typing import TYPE_CHECKING

import pytest
from tests.fixtures.model_checks import projected_model_checks
from tests.integration.conformance.corpus import exact, load_case, read_spec
from tests.integration.conformance.reader import replay_rows
from tests.jbt.artifacts.snapshot_inputs import validate_projection
from tests.jbt.model.test_resolution import history, source

from jbt.artifacts.decisions import decode_decision_body, encode_decision_body
from jbt.artifacts.integrity import byte_digest
from jbt.checks.results import CheckKind, CheckStatus
from jbt.contracts.tables.sequences import validate_source_sequence_directions
from jbt.contracts.values import objects, text
from jbt.domain.canonical import JsonValue, encode_json
from jbt.domain.decisions import ReviewBasisRef, decision_kind
from jbt.domain.identity import (
    AcquiredAnchor,
    AuthoredAnchor,
    Occurrence,
    event_id,
    revision_id,
    source_record_digest,
)
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.journal import (
    JournalEntry,
    JournalHead,
    JournalOperation,
    entry_digest,
    select_journal,
)
from jbt.model.review import Decision
from jbt.runtime.derivations import derivation_catalog
from jbt.runtime.interpretation import Interpretation, interpret
from jbt.runtime.inventory import inventory_issues
from jbt.runtime.outputs import ledger, summary
from jbt.runtime.project import ExtractInput, read_project
from jbt.runtime.review.boundary import Boundary
from jbt.runtime.review.requests import (
    DecisionRequest,
    LotSelectionRequest,
    TransferRequest,
)
from jbt.runtime.source_checks import retained_source_checks
from jbt.runtime.table_checks import coverage_roles

if TYPE_CHECKING:
    from tests.integration.conformance.reader import ReplayResult

    from jbt.domain.guards import GuardTarget
    from jbt.runtime.project import Project

pytestmark = pytest.mark.integration
ROUNDING: dict[str, JsonValue] = {
    "scale": 2,
    "mode": "half_even",
    "residual": "final_slice",
}
DATES = ("authorized", "traded", "posted", "settled", "value")
IDS = {
    "three-lot-disposal": ("third-acquisition", "three-way-sale"),
    "rounding": ("thirds-buy", "thirds-sale1", "thirds-sale2", "thirds-sale3"),
    "brokerage": ("broker-open", "broker-fee"),
    "compound-expensed": ("buy", "sell"),
    "compound-capitalized": ("buy", "sell"),
}
POSITIONS = {
    "AQ": "shares",
    "BQ": "other-shares",
    "cash-A": "cash",
    "cash-B": "card-cash",
    "debt": "card-cash",
}
CATEGORIES = {"opening-equity": "equity", "expense": "expense"}


def _declare(
    project: dict,
    key: str,
    kind: str,
    *,
    valid_from: date | None = None,
    **fields: JsonValue,
) -> str:
    payload = {"schema_version": 1, "kind": kind, **fields}
    project["declarations"].append(
        {
            "key": key,
            "valid_from": valid_from.isoformat() if valid_from else None,
            "valid_to": None,
            "payload": payload,
        }
    )
    return revision_id(
        EntityId(project["entity_id"]),
        SemanticKey(key),
        effective_from=valid_from,
        effective_to=None,
        payload=payload,
    ).value


def _leg(  # noqa: PLR0913 - independent leg evidence fields
    key: str,
    commodity: str,
    amount: str,
    role: str,
    *,
    position: str | None = None,
    category: str | None = None,
    broker: str | None = None,
) -> dict[str, JsonValue]:
    return {
        "posting_key": key,
        "commodity_id": commodity,
        "amount": exact(amount),
        "account_id": ("card" if position in {"card-cash", "other-shares"} else "bank")
        if position
        else None,
        "category_id": category,
        "posting_role": role,
        "leg_kind": "position" if position else "boundary",
        "position_id": position,
        "symbol_as_stated": None,
        "broker_lot_id": broker,
        "price_per_unit": None,
        "price_commodity_id": None,
        "original_amount": None,
        "original_commodity_id": None,
        "fx_rate_as_stated": None,
        "fx_base_commodity_id": None,
        "fx_quote_commodity_id": None,
        **dict.fromkeys(f"date_{role}" for role in DATES),
        **dict.fromkeys((f"date_{role}_mode" for role in DATES), "inherit"),
    }


def _transaction(  # noqa: PLR0913 - independent authored event evidence
    project: dict,
    key: str,
    when: str,
    legs: list[dict[str, JsonValue]],
    *,
    kind: str = "transaction",
    evidence: tuple[dict, ...] = (),
    dates: dict[str, str] | None = None,
) -> str:
    encoded_legs: list[JsonValue] = [*legs]
    _declare(
        project,
        key,
        "authored_fact",
        event_key="fact",
        fact_kind="transaction",
        record={
            "event_kind": kind,
            "event_state": "recognized",
            "review_state": "reviewed",
            "payee": None,
            "narration": key,
            "description_as_stated": None,
            "links": [],
            "tags": [],
            **dict.fromkeys(f"date_{role}" for role in DATES),
            "date_posted": when,
            "date_traded": when,
            **(dates or {}),
            "legs": encoded_legs,
        },
        evidence=list(evidence),
    )
    return event_id(
        EntityId(project["entity_id"]),
        Occurrence(AuthoredAnchor(SemanticKey(key)), SemanticKey("fact")),
    ).value


def _configure(project: dict, treatment: str, method: str) -> None:
    fee = _declare(
        project,
        "broker-fees",
        "fee_attribution",
        method="pro_rata_units",
        acquisition_treatment=treatment,
        rounding=ROUNDING,
        slices=[],
    )
    booking = _declare(
        project,
        "broker-book",
        "booking",
        position_ids=["other-shares", "shares"],
        method=method,
        acquisition_date_role="traded",
        fee_attribution_declaration_id=fee,
        result_category_id="result",
        rounding=ROUNDING,
        tie_break="origin_key",
    )
    declarations = {item["key"]: item["payload"] for item in project["declarations"]}
    share = deepcopy(declarations["usd"])
    share.pop("schema_version")
    share.pop("kind")
    share.update(commodity_id="Q", name="Synthetic shares", commodity_kind="equity")
    share["symbols"][0].update(symbol="Q", symbol_id="share-symbol")
    _declare(
        project, "share-commodity", "commodity", valid_from=date(2025, 12, 31), **share
    )
    for position in ("shares", "other-shares"):
        stock = deepcopy(declarations["cash"])
        stock.pop("schema_version")
        stock.pop("kind")
        stock.update(
            position_id=position,
            account_id="card" if position == "other-shares" else "bank",
            commodity_id="Q",
            position_kind="property",
            counterparty_id=None,
            measurement_kind="cost",
            inventory_method="individual",
            booking_declaration_id=booking,
        )
        _declare(project, position, "position", **stock)
    category = deepcopy(declarations["expense"])
    category.pop("schema_version")
    category.pop("kind")
    category.update(category_id="result", name="Book result", category_type="income")
    _declare(
        project,
        "book-result-category",
        "category",
        valid_from=date(2025, 12, 31),
        **category,
    )
    for table, key, name in (
        ("positions", "shares", "Assets:Broker:Shares"),
        ("positions", "other-shares", "Assets:Broker:OtherShares"),
        ("categories", "result", "Income:BookResult"),
    ):
        project["configuration"]["rendering"].append(
            {
                "entity_id": project["entity_id"],
                "sink": "beancount",
                "target": {"table": table, "key": [key]},
                "positive_name": name,
                "negative_name": None,
                "primary_date_role": "posted",
            }
        )


def _opening(  # noqa: PLR0913 - opening evidence is separate from movement
    project: dict,
    event: str,
    posting: str,
    position: str,
    evidence: tuple[dict, ...],
    *,
    units: str,
    principal: str | None,
    acquired: str | None,
    origin: str,
    broker: str | None = None,
) -> None:
    _declare(
        project,
        f"historic-{origin}",
        "opening_lot",
        opening_txn_id=event,
        posting_key=posting,
        position_id=position,
        origin_key=origin,
        units=exact(units),
        acquisition_date=acquired,
        principal={"amount": exact(principal), "commodity_id": "USD"}
        if principal
        else None,
        fees=[],
        fees_complete=True,
        broker_lot_id=broker,
        book_commodity_id="USD",
        evidence=list(evidence),
    )


def _seed(project: dict, case: str, evidence: tuple[dict, ...]) -> None:
    if case == "three-lot-disposal":
        # Already-held lots; the upstream transfer isn't replayed here.
        event = _transaction(
            project,
            "prior-lots",
            "2026-01-05",
            [
                _leg("held", "Q", "4", "principal", position="shares"),
                _leg("equity", "USD", "-60", "principal", category="equity"),
            ],
            kind="opening",
            evidence=evidence,
        )
        for label, amount in (("FIRST", "20"), ("SECOND", "40")):
            _opening(
                project,
                event,
                "held",
                "shares",
                evidence,
                units="2",
                principal=amount,
                acquired="2026-01-02",
                origin=label,
                broker=label,
            )
    elif case.startswith("compound-"):
        _transaction(
            project,
            "prior-other-shares",
            "2026-02-10",
            [
                _leg("held", "Q", "8", "principal", position="other-shares"),
                _leg("prior-cash", "USD", "-40.8", "cash", position="card-cash"),
                _leg("prior-fee", "USD", "0.8", "fee", category="expense"),
            ],
            dates={"date_traded": "2026-01-30"},
        )


def _input_legs(event: dict) -> list[dict[str, JsonValue]]:
    # This allowlist reads economic inputs, not operation/weight/allocation oracles.
    return [
        _leg(
            leg["id"],
            leg["commodity"],
            leg["amount"],
            leg["role"],
            position=POSITIONS.get(leg.get("position")),
            category=CATEGORIES.get(leg.get("category")),
            broker=leg.get("broker_lot_id"),
        )
        for leg in event["legs"]
        if leg["role"] != "book_result"
    ]


def _authored_project(
    treatment: str, method: str, *, retain_source: bool
) -> tuple[dict, tuple[bytes, ...], tuple[dict, ...]]:
    project, extracts = history(())
    evidence = ()
    if retain_source:
        opening = next(
            item for item in project["declarations"] if item["key"] == "initial-cash"
        )
        evidence = tuple(opening["payload"]["evidence"])
    else:
        project["sources"] = []
        extracts = ()
    project["declarations"] = [
        item
        for item in project["declarations"]
        if item["payload"]["kind"] != "authored_fact"
    ]
    project["configuration"]["as_of"] = "2026-03-05"
    _configure(project, treatment, method)
    return project, extracts, evidence


def _case(case: str) -> tuple[dict, tuple[bytes, ...]]:
    treatment = "capitalized" if case == "compound-capitalized" else "expensed"
    project, extracts, evidence = _authored_project(
        treatment, "FIFO", retain_source=case in {"brokerage", "three-lot-disposal"}
    )
    _seed(project, case, evidence)
    spec = read_spec(case + ".json")
    for event in spec["events"]:
        key = event["id"]
        if key not in IDS[case]:
            continue
        legs = _input_legs(event)
        if key == "buy" and treatment == "capitalized":
            for leg in legs:
                if leg["posting_role"] == "fee":
                    leg["category_id"] = None
        if key == "third-acquisition":
            legs[0]["broker_lot_id"] = "THIRD"
        if key == "three-way-sale":
            legs[0]["broker_matches"] = [
                {"broker_lot_id": label, "units": exact(units)}
                for label, units in (("FIRST", "1"), ("SECOND", "1"), ("THIRD", "2"))
            ]
        identity = _transaction(
            project,
            key,
            event["date"],
            legs,
            kind=event.get("kind", "transaction"),
            evidence=evidence if key == "broker-open" else (),
            dates=event.get("dates"),
        )
        if key == "broker-open":
            _opening(
                project,
                identity,
                "broker-shares",
                "shares",
                evidence,
                units="10",
                principal="50",
                acquired="2024-06-10",
                origin="historic-purchase",
                broker="LOT-PAST",
            )
    return project, extracts


def _run(
    value: dict, extracts: tuple[bytes, ...], decisions: tuple[Decision, ...] = ()
) -> tuple[Project, Interpretation]:
    project = read_project(value)
    inputs = tuple(
        ExtractInput.from_bytes(selection, payload)
        for selection, payload in zip(project.sources, extracts, strict=True)
    )
    entries = tuple(decision.entry for decision in decisions)
    journal = select_journal(
        entries,
        head=JournalHead(len(entries), entry_digest(entries[-1]) if entries else None),
    )
    return project, interpret(project, inputs, decisions, journal, ())


def _reviewed_decision(
    model: Interpretation, request: DecisionRequest, *, prior: Decision | None = None
) -> Decision:
    selection = request.resolve(Boundary(model.tail, frozenset()))
    expected = selection.target
    body = selection.body(ReviewBasisRef("a" * 64, "b" * 64))
    payload = encode_decision_body(body)
    return Decision(
        JournalEntry(
            1 if prior is None else prior.entry.sequence + 1,
            entry_digest(prior.entry) if prior else None,
            body.entity,
            SemanticKey(decision_kind(body).value),
            decision_kind(body),
            JournalOperation.RECORD,
            None,
            body.review.attempt_digest,
            "Synthetic reviewed evidence",
            byte_digest(payload),
        ),
        decode_decision_body(payload),
        expected,
    )


def _transit_position(project: dict) -> None:
    booking = next(d for d in project["declarations"] if d["key"] == "broker-book")
    booking["payload"]["position_ids"].append("transit-Q")
    new_revision = revision_id(
        EntityId(project["entity_id"]),
        SemanticKey("broker-book"),
        effective_from=None,
        effective_to=None,
        payload=booking["payload"],
    ).value
    for item in project["declarations"]:
        if item["key"] in {"shares", "other-shares"}:
            item["payload"]["booking_declaration_id"] = new_revision
    account = deepcopy(next(d for d in project["declarations"] if d["key"] == "bank"))
    account["key"] = "internal"
    account["payload"].update(
        account_id="internal",
        bindings=[],
        statements_expected=False,
        period_rule="none",
        expected_periods=[],
    )
    position = deepcopy(
        next(d for d in project["declarations"] if d["key"] == "shares")
    )
    position["key"] = "transit-Q"
    position["payload"].update(
        position_id="transit-Q",
        account_id="internal",
        purpose="in_transit",
        position_kind="claim",
        counterparty_id="issuer",
    )
    project["declarations"].extend([account, position])
    project["configuration"]["rendering"].append(
        {
            "entity_id": project["entity_id"],
            "sink": "beancount",
            "target": {"table": "positions", "key": ["transit-Q"]},
            "positive_name": "Assets:Broker:Transit",
            "negative_name": None,
            "primary_date_role": "posted",
        }
    )


def _descending_ordinals(
    project: dict, extract: dict, ordinals: dict[str, str]
) -> None:
    scope = extract["source_scope_id"]
    project["registries"]["observation_fields"].extend(
        {
            "field_name": field,
            "value_type": value_type,
            "units": units,
            "payload_schema": None,
        }
        for field, value_type, units in (
            ("source.sequence", "decimal", "ordinal"),
            ("source.sequence_domain", "text", "none"),
        )
    )
    project["registries"]["source_sequences"].append(
        {
            "source_scope_id": scope,
            "sequence_domain": "custody",
            "field_name": "source.sequence",
            "direction": "descending",
        }
    )
    for record in list(extract["records"]):
        if record["kind"] != "transaction" or record["source_key"] not in ordinals:
            continue
        section = record["source_section"]
        locators = []
        number = ordinals[record["source_key"]]
        for field in ("source.sequence", "source.sequence_domain"):
            locator = f"{record['record_locator']}:{field}"
            locators.append(locator)
            ordinal = field == "source.sequence"
            extract["records"].append(
                {
                    **record,
                    "kind": "observation",
                    "source_record_id": source_record_digest(
                        AcquiredAnchor(
                            extract["source_blob_digest"],
                            SemanticKey(scope),
                            SemanticKey(section),
                            SemanticKey(locator),
                        )
                    ),
                    "record_locator": locator,
                    "external_record_id": None,
                    "source_key_domain": None,
                    "source_key": None,
                    "source_correction": None,
                    "payload": {
                        "subject_source_record_id": record["source_record_id"],
                        "field_name": field,
                        "observation_kind": "source_field",
                        "value_type": "decimal" if ordinal else "text",
                        "decimal_value": exact(number) if ordinal else None,
                        "text_value": None if ordinal else "custody",
                        "date_value": None,
                        "commodity_token": None,
                    },
                }
            )
        context = next(
            item
            for item in extract["source_scope"]["sections"]
            if item["section_id"] == section
        )
        context["evidence_parts"].append(
            {
                "part_key": f"custody-sequence-{record['source_key']}",
                "kind": "observation_set",
                "record_locators": sorted(locators),
            }
        )


def _assert_source_edge(
    project: dict, tables: dict, outgoing: str, incoming: str
) -> None:
    validate_source_sequence_directions(tables, [project["registries"]])
    (edge,) = [
        row
        for row in tables["book_step_dependencies"]
        if row["constraint_kind"] == "source_sequence"
    ]
    step_ids = {row["posting_id"]: row["step_id"] for row in tables["postings"]}
    assert (edge["before_step_id"], edge["after_step_id"]) == (
        step_ids[outgoing],
        step_ids[incoming],
    )


def _inventory_totals(replay: ReplayResult, position: str) -> tuple[Fraction, Fraction]:
    units, principal = Fraction(0), Fraction(0)
    for key, holding in replay.inventory.items():
        if key[1] == position:
            assert holding.principal is not None
            units += holding.units
            principal += holding.principal
    return units, principal


def _transfer_members(tail: tuple[GuardTarget, ...], units: int) -> tuple[str, str]:
    leg_ids = {}
    for item in tail:
        if item.reference.table.value != "review_legs":
            continue
        leg = json.loads(
            str(next(field.value for field in item.fields if field.name == "leg"))
        )
        if leg["account"] is not None and leg["commodity"] == "Q":
            leg_ids[leg["account"], int(leg["amount"]["coefficient"])] = text(
                item.reference.key[0], "leg"
            )
    return leg_ids["bank", -units], leg_ids["card", units]


@pytest.mark.parametrize(
    ("cases", "dated"),
    [(("multi-origin", "multi-origin-alternative"), False), (("in-transit",), True)],
    ids=("same-day", "dated"),
)
def test_transfer_processor_preserves_the_reviewed_origins(
    cases: tuple[str, ...], *, dated: bool
) -> None:
    evidence = read_spec(cases[0] + ".json")["processor_input"]
    move = evidence["transfer"]
    source_project, extracts = history(
        (
            source(
                bank=(("depart", move["departure"], -move["units"]),),
                card=(("arrive", move["arrival"], move["units"]),),
                bank_balance=-60,
                card_balance=0,
            ),
        )
    )
    project, _, _ = _authored_project("expensed", "STRICT", retain_source=False)
    project["declarations"].extend(
        item
        for item in source_project["declarations"]
        if item["payload"]["kind"] == "authored_fact"
    )
    project["sources"] = [
        json.loads(payload)["source_blob_digest"] for payload in extracts
    ]
    _transit_position(project)
    retained = json.loads(extracts[-1])
    for record in retained["records"]:
        if record["kind"] == "transaction":
            record["payload"]["legs"][0].update(
                {"commodity_token": "Q", "posting_role": "principal"}
            )
    if not dated:
        _descending_ordinals(project, retained, {"depart": "9", "arrive": "3"})
    extracts = (*extracts[:-1], encode_json(retained, integer_strings=False))
    for fill in evidence["fills"]:
        _transaction(
            project,
            fill["key"],
            fill["date"],
            [
                _leg(
                    "shares",
                    "Q",
                    fill["units"],
                    "principal",
                    position="shares",
                    broker=fill["key"],
                ),
                _leg("cash", "USD", fill["cash"], "cash", position="cash"),
            ],
        )
    _, initial = _run(project, extracts)
    outgoing, incoming = _transfer_members(initial.tail, move["units"])
    link = _reviewed_decision(initial, TransferRequest((outgoing,), (incoming,), "Q"))
    _, ambiguous = _run(project, extracts, (link,))
    (issue,) = inventory_issues(ambiguous.book)
    assert issue["code"] == "ambiguous_lot"
    lots = {
        item["broker_lot_id"]: text(item["lot_id"], "lot")
        for item in objects(issue["candidates"], "candidates")
    }
    for case in cases:
        reviewed = read_spec(case + ".json")["processor_input"]
        assert reviewed["fills"] == evidence["fills"]
        assert reviewed["transfer"] == move
        select = _reviewed_decision(
            ambiguous,
            LotSelectionRequest(
                outgoing,
                tuple(
                    ("shares", lots[fill["key"]], units)
                    for fill, units in zip(
                        reviewed["fills"], reviewed["selection"], strict=True
                    )
                ),
            ),
            prior=link,
        )
        parsed, booked = _run(project, extracts, (link, select))
        assert not [item for item in booked.book.resolution.findings if item.blocking]
        tables = booked.tables
        validate_projection(parsed, tables)
        if case == "multi-origin":
            _assert_source_edge(project, tables, outgoing, incoming)
        _assert_transfer_result(case, parsed, tables)


def _assert_transfer_result(case: str, parsed: Project, tables: dict) -> None:
    expected = read_spec(case + ".json")["expected_answers"]["inventory"]
    replay = replay_rows(tables, entity=parsed.entity.value)
    for alias in ("AQ", "BQ"):
        assert _inventory_totals(replay, POSITIONS[alias]) == (
            Fraction(expected[alias]["units"]),
            Fraction(expected[alias]["principal"]),
        )
    assert len(tables["lots"]) == 2
    assert tables["disposals"] == []
    assert (
        len(
            [
                row
                for row in tables["inventory_allocations"]
                if row["allocation_kind"] == "transfer"
            ]
        )
        == 4
    )
    if case == "in-transit":
        prefix = replay_rows(
            tables, entity=parsed.entity.value, effective_date=date(2026, 1, 6)
        )
        assert _inventory_totals(prefix, "transit-Q") == (6, 100)
        assert b"Assets:Broker:Transit" in ledger(parsed, tables)


def _value(row: dict, name: str) -> Fraction:
    return Fraction(int(row[f"{name}_coefficient"]), 10 ** row[f"{name}_scale"])


def _reductions(tables: dict, event: str) -> tuple[list[dict], list[dict]]:
    posting = next(
        row
        for row in tables["postings"]
        if row["txn_id"] == event
        and row["posting_role"] == "principal"
        and row["position_id"]
    )
    changes = [
        row
        for row in tables["inventory_changes"]
        if row["posting_id"] == posting["posting_id"]
    ]
    allocation_ids = {row["allocation_id"] for row in changes}
    return changes, [
        row for row in tables["disposals"] if row["allocation_id"] in allocation_ids
    ]


@pytest.mark.parametrize("case", IDS)
def test_individual_cost_processor(case: str) -> None:
    project, model = _run(*_case(case))
    assert not [item for item in model.book.resolution.findings if item.blocking]
    tables = model.tables
    validate_projection(project, tables)
    expected = load_case(case)
    replay = replay_rows(tables, entity=project.entity.value)
    event_ids = {
        row["narration"]: text(row["txn_id"], "transaction")
        for row in tables["transactions"]
    }
    if case == "brokerage":
        (lot,) = tables["lots"]
        assert (
            lot["acquisition_date"] == expected.expected_answers["historic_acquisition"]
        )
        assert replay.quantity_positions == {
            (project.entity.value, "cash"): 97,
            (project.entity.value, "card-cash"): -40,
        }
        assert sum(item.units for item in replay.inventory.values()) == 10
        assert _value(tables["inventory_changes"][0], "principal_delta") == 50
    elif case == "rounding":
        released = [
            -_value(_reductions(tables, event_ids[key])[0][0], "principal_delta")
            for key in IDS[case][1:]
        ]
        amounts = expected.expected_answers["consumed_principal"]
        assert isinstance(amounts, list)
        assert released == [Fraction(str(amount)) for amount in amounts]
        assert sum(item.units for item in replay.inventory.values()) == 0
    else:
        key = IDS[case][-1]
        changes, disposals = _reductions(tables, event_ids[key])
        expected_changes, expected_disposals = _reductions(
            expected.tables, expected.aliases[key]
        )
        assert _disposal_slices(changes, disposals) == _disposal_slices(
            expected_changes, expected_disposals
        )
        assert sorted(
            _value(row, "amount")
            for row in tables["postings"]
            if row["posting_role"] == "book_result"
        ) == sorted(
            _value(row, "amount")
            for row in expected.tables["postings"]
            if row["posting_role"] == "book_result"
        )
    if case == "three-lot-disposal":
        matches = [
            json.loads(text(row["text_value"], "observation"))
            for row in tables["observations"]
            if row["field_name"] == "broker.lot_match"
        ]
        assert sorted(matches, key=lambda match: match["match_index"]) == [
            {"broker_lot_id": label, "units": exact(units), "match_index": index}
            for index, (label, units) in enumerate(
                (("FIRST", "1"), ("SECOND", "1"), ("THIRD", "2"))
            )
        ]
    if case == "compound-capitalized":
        assert b"capitalized_fee_posting_ids:" in ledger(project, tables)
        reported = summary(project, tables, checks=[], baseline=None)
        assert "result" not in {
            row["category_id"] for row in objects(reported["category_flows"], "flows")
        }
        assert [
            row["amount"]
            for row in objects(reported["category_flows"], "flows")
            if row["category_id"] == "expense"
        ] == [exact("1")]


def _disposal_slices(changes: list[dict], disposals: list[dict]) -> list[tuple]:
    proceeds = {row["allocation_id"]: row for row in disposals}
    return sorted(
        (
            _value(row, "units_delta"),
            _value(row, "principal_delta"),
            _value(row, "capitalized_fee_delta"),
            _value(row, "expensed_fee_delta"),
            _value(proceeds[row["allocation_id"]], "proceeds_total"),
            _value(proceeds[row["allocation_id"]], "disposal_fees_total"),
        )
        for row in changes
    )


def test_strict_candidate_diagnostics_are_retained_without_partial_disposal() -> None:
    value, extracts, _ = _authored_project("expensed", "STRICT", retain_source=False)
    for day, (label, units, cash) in enumerate(
        (("FIRST", "2", "-20"), ("SECOND", "2", "-40"), (None, "-1", "25")),
        start=1,
    ):
        _transaction(
            value,
            f"trade-{day}",
            f"2026-01-0{day}",
            [
                _leg(
                    "shares", "Q", units, "principal", position="shares", broker=label
                ),
                _leg("cash", "USD", cash, "cash", position="cash"),
            ],
        )
    _, model = _run(value, extracts)
    (issue,) = inventory_issues(model.book)
    assert issue["code"] == "ambiguous_lot"
    assert issue["blocking"]
    assert sorted(
        text(item["broker_lot_id"], "broker lot")
        for item in objects(issue["candidates"], "candidates")
    ) == [
        "FIRST",
        "SECOND",
    ]
    assert model.tables["disposals"] == []


@pytest.mark.parametrize("cash_principal", [None, "99"])
def test_extracted_fill_reconciles_stated_principal_on_both_position_legs(
    cash_principal: str | None,
) -> None:
    value, extracts = history(
        (
            source(
                bank=(("buy", "20260130", -102),),
                card=(),
                bank_balance=-2,
                card_balance=0,
            ),
        )
    )
    _configure(value, "expensed", "FIFO")
    retained = json.loads(extracts[-1])
    fill = next(
        record for record in retained["records"] if record["kind"] == "transaction"
    )
    fill["payload"]["date_traded"] = "2026-01-29"
    (cash,) = fill["payload"]["legs"]
    if cash_principal is not None:
        cash["components"] = [
            {
                "component_key": "stated-principal",
                "component_kind": "principal",
                "amount": exact(cash_principal),
                "commodity_token": "USD",
                "basis": "total",
            }
        ]
    fill["payload"]["legs"].insert(
        0,
        {
            **cash,
            "posting_key": "shares",
            "commodity_token": "Q",
            "amount": exact("10"),
            "posting_role": "principal",
            "broker_lot_id": "BUY-1",
            "price_per_unit": exact("9.99"),
            "price_commodity_token": "USD",
            "date_posted_mode": "value",
            "date_posted": "2026-01-31",
            "components": [
                {
                    "component_key": "gross",
                    "component_kind": "principal",
                    "amount": exact("100"),
                    "commodity_token": "USD",
                    "basis": "total",
                },
                {
                    "component_key": "fee",
                    "component_kind": "commission",
                    "amount": exact("2"),
                    "commodity_token": "USD",
                    "basis": "total",
                },
            ],
        },
    )
    extracts = (*extracts[:-1], encode_json(retained, integer_strings=False))
    project, model = _run(value, extracts)
    if cash_principal is not None:
        (issue,) = inventory_issues(model.book)
        assert issue["code"] == "unbalanced_booking_weights"
        assert issue["blocking"]
        assert model.tables["lots"] == []
        return
    assert [
        finding.code.value
        for finding in model.book.resolution.findings
        if finding.blocking
    ] == []
    assert any(
        finding.code.value == "stated_total_disagrees_with_unit_price"
        for finding in model.book.resolution.findings
    )
    tables = model.tables
    validate_projection(project, tables)
    derivation_catalog(project, model.derivations)
    inputs = tuple(
        ExtractInput.from_bytes(selection, payload)
        for selection, payload in zip(project.sources, extracts, strict=True)
    )
    source_checks = retained_source_checks(project, inputs)
    model_checks = projected_model_checks(
        tables, frozenset({CheckKind.MODEL}), coverage_roles(project)
    )
    assert source_checks
    assert all(check.status == CheckStatus.PASS for check in source_checks)
    assert model_checks
    assert all(check.status == CheckStatus.PASS for check in model_checks)
    (lot,) = tables["lots"]
    assert lot["acquisition_date"] == "2026-01-29"
    transaction = next(
        row["txn_id"]
        for row in tables["postings"]
        if row["posting_id"] == lot["origin_posting_id"]
    )
    postings = [row for row in tables["postings"] if row["txn_id"] == transaction]
    assert {row["posting_role"]: row["date_posted"] for row in postings} == {
        "cash": None,
        "principal": "2026-01-31",
        "commission": "2026-01-31",
    }
    assert sorted((row["posting_role"], _value(row, "amount")) for row in postings) == [
        ("cash", -102),
        ("commission", 2),
        ("principal", 10),
    ]
    assert (
        next(row for row in postings if row["posting_role"] == "principal")[
            "broker_lot_id"
        ]
        == "BUY-1"
    )
    assert {
        _value(row, "decimal_value")
        for row in tables["observations"]
        if row["record_kind"] == "postings"
        and text(row["field_name"], "observation field").startswith("component.")
    } == {100, 2}


@pytest.mark.parametrize("principal", ["100", "99"])
def test_authored_principal_is_retained_and_required_to_balance(principal: str) -> None:
    value, extracts, _ = _authored_project("expensed", "STRICT", retain_source=False)
    shares = _leg("shares", "Q", "10", "principal", position="shares")
    shares["components"] = [
        {
            "component_key": "stated-principal",
            "component_kind": "principal",
            "amount": exact(principal),
            "commodity_id": "USD",
            "basis": "total",
        }
    ]
    _transaction(
        value,
        "buy",
        "2026-01-02",
        [shares, _leg("cash", "USD", "-100", "cash", position="cash")],
    )
    _, model = _run(value, extracts)
    if principal != "100":
        (issue,) = inventory_issues(model.book)
        assert issue["code"] == "unbalanced_booking_weights"
        assert model.tables["lots"] == []
        return
    (observation,) = model.tables["observations"]
    assert _value(observation, "decimal_value") == 100
    assert observation["declaration_id"] is not None
