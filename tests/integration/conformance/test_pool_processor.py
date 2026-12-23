import json
from copy import deepcopy
from datetime import date
from fractions import Fraction

import pytest
from tests.integration.conformance.corpus import exact, read_spec
from tests.integration.conformance.reader import allocation_ancestors, replay_rows
from tests.integration.conformance.test_booking_processor import (
    ROUNDING,
    _authored_project,
    _declare,
    _leg,
    _opening,
    _reviewed_decision,
    _run,
    _transaction,
    _transfer_members,
    _transit_position,
    _value,
)
from tests.jbt.artifacts.snapshot_inputs import validate_projection
from tests.jbt.model.test_resolution import history, source

from jbt.artifacts.beancount.policy import BeancountProjectionError
from jbt.contracts.primitives import ContractError
from jbt.contracts.values import text
from jbt.domain.canonical import JsonValue, encode_json
from jbt.domain.identity import child_id, revision_id
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.runtime.derivations import derivation_catalog
from jbt.runtime.inventory import inventory_issues
from jbt.runtime.outputs import ledger
from jbt.runtime.review.requests import TransferRequest

pytestmark = pytest.mark.integration
POSITIONS = {
    "AP": "shares",
    "BP": "other-shares",
    "FXP": "foreign-shares",
    "cash-A": "cash",
    "eur-A": "euro-cash",
}


def _foreign_positions(project: dict, fee_method: str) -> None:
    declarations = {item["key"]: item["payload"] for item in project["declarations"]}
    booking = declarations["broker-book"]
    foreign_booking = {
        key: value
        for key, value in booking.items()
        if key not in {"kind", "schema_version"}
    }
    foreign_booking["position_ids"] = ["foreign-shares"]
    if fee_method != "pro_rata_units":
        foreign_booking["fee_attribution_declaration_id"] = _declare(
            project,
            "foreign-fees",
            "fee_attribution",
            method=fee_method,
            acquisition_treatment="expensed",
            rounding=ROUNDING,
            slices=[],
        )
    revision = _declare(project, "foreign-book", "booking", **foreign_booking)
    for template, new, kind, changes in (
        ("usd", "euro", "commodity", {"commodity_id": "EUR", "name": "Synthetic euro"}),
        (
            "share-commodity",
            "foreign",
            "commodity",
            {"commodity_id": "R", "name": "Synthetic fund"},
        ),
        (
            "cash",
            "euro-cash",
            "position",
            {"position_id": "euro-cash", "commodity_id": "EUR"},
        ),
        (
            "shares",
            "foreign-shares",
            "position",
            {
                "position_id": "foreign-shares",
                "commodity_id": "R",
                "booking_declaration_id": revision,
            },
        ),
    ):
        payload = deepcopy(declarations[template])
        payload.pop("kind")
        payload.pop("schema_version")
        payload.update(changes)
        if kind == "commodity":
            payload["symbols"][0].update(
                symbol=changes["commodity_id"], symbol_id=f"{new}-symbol"
            )
        _declare(
            project,
            new,
            kind,
            valid_from=date(2025, 12, 31) if kind == "commodity" else None,
            **payload,
        )
        if kind == "position":
            project["configuration"]["rendering"].append(
                {
                    "entity_id": project["entity_id"],
                    "sink": "beancount",
                    "target": {"table": "positions", "key": [new]},
                    "positive_name": "Assets:Broker:" + new.title().replace("-", ""),
                    "negative_name": None,
                    "primary_date_role": "posted",
                }
            )


def _transfer_extracts(project: dict) -> tuple[bytes, ...]:
    _, extracts = history(
        (
            source(
                bank=(("depart", "20260105", -6),),
                card=(("arrive", "20260106", 6),),
                bank_balance=-6,
                card_balance=6,
            ),
        )
    )
    project["sources"] = [
        json.loads(payload)["source_blob_digest"] for payload in extracts
    ]
    retained = json.loads(extracts[-1])
    for record in retained["records"]:
        if record["kind"] == "transaction":
            record["payload"]["legs"][0].update(
                {"commodity_token": "Q", "posting_role": "principal"}
            )
    _transit_position(project)
    return (*extracts[:-1], encode_json(retained, integer_strings=False))


def _pool_fixture(
    *, transfer: bool, foreign_fees: bool = False, fee_method: str = "pro_rata_units"
) -> tuple[dict, tuple[bytes, ...], dict]:
    spec = read_spec("pools.json")
    project, extracts, _ = _authored_project("expensed", "AVERAGE", retain_source=False)
    if transfer:
        extracts = _transfer_extracts(project)
    _foreign_positions(project, fee_method)
    declarations = {item["key"]: item["payload"] for item in project["declarations"]}
    for position in (
        "shares",
        "other-shares",
        "foreign-shares",
        *(("transit-Q",) if transfer else ()),
    ):
        declarations[position]["inventory_method"] = "pooled"
    entity = EntityId(project["entity_id"])
    quotes: list[JsonValue] = []
    for event in spec["events"]:
        if event["id"] == "pool-transfer":
            continue
        if not transfer and event["id"] != "fx-entry":
            continue
        legs = [
            _leg(
                leg["id"],
                leg["commodity"],
                leg["amount"],
                leg["role"],
                position=POSITIONS[leg["position"]],
            )
            for leg in event["legs"]
            if leg["role"] != "book_result"
        ]
        if foreign_fees:
            assert event["id"] == "fx-entry"
            legs[1]["amount"] = exact("-50.02")
            legs.extend(
                _leg(key, "EUR", "0.01", "fee", category="expense")
                for key in ("first-fee", "second-fee")
            )
        transaction = _transaction(project, event["id"], event["date"], legs)
        if event["id"] == "fx-entry":
            root = child_id(
                child_id(
                    RecordId(entity, RecordKind.EVENT, transaction),
                    RecordKind.LEG,
                    SemanticKey("fx-r"),
                ),
                RecordKind.LOT,
                SemanticKey("acquisition"),
            )
            fact = project["declarations"][-1]
            evidence = revision_id(
                entity,
                SemanticKey(fact["key"]),
                effective_from=None,
                effective_to=None,
                payload=fact["payload"],
            )
            (quote,) = next(
                policy["payload"]["conversions"]
                for policy in spec["policies"]
                if policy["id"] == "PFX"
            )
            principal_quote: dict[str, JsonValue] = {
                **quote,
                "lot_id": root.value,
                "source_commodity_id": quote["source_commodity_id"][1:],
                "target_commodity_id": quote["target_commodity_id"][1:],
                "rate": exact(quote["rate"]["n"]),
                "evidence": [{"kind": "declaration", "id": evidence.value}],
            }
            if foreign_fees:
                quotes.append(
                    {
                        **principal_quote,
                        "component_kind": "expensed_fee",
                        "rate": exact("1.5"),
                    }
                )
            quotes.append(principal_quote)
    for pool, position in (
        ("P", "shares"),
        ("P2", "other-shares"),
        ("PFX", "foreign-shares"),
        *((("transit-policy", "transit-Q"),) if transfer else ()),
    ):
        _declare(
            project,
            pool,
            "pool",
            pool_id=pool,
            position_id=position,
            book_commodity_id="USD",
            booking_declaration_id=declarations[position]["booking_declaration_id"],
            eligibility={"mode": "all_origins", "lot_ids": []},
            fee_treatment="expensed",
            rounding=ROUNDING,
            conversions=quotes if pool == "PFX" else [],
        )
    return (
        project,
        extracts,
        next(
            item["payload"]["conversions"][-1]
            for item in project["declarations"]
            if item["key"] == "PFX"
        ),
    )


def test_pools_replay_fixture_through_reviewed_transit_and_conversion() -> None:
    value, extracts, quote = _pool_fixture(transfer=True)
    _, initial = _run(value, extracts)
    outgoing, incoming = _transfer_members(initial.tail, 6)
    link = _reviewed_decision(initial, TransferRequest((outgoing,), (incoming,), "Q"))
    project, model = _run(value, extracts, (link,))
    assert not [item for item in model.book.resolution.findings if item.blocking]
    tables = model.tables
    validate_projection(project, tables)
    derivations, _ = derivation_catalog(project, model.derivations)
    assert any(row["derivation_id"] == "pooled-cost-v1" for row in derivations)
    expected = read_spec("pools.json")["expected_answers"]
    replay = replay_rows(tables, entity=project.entity.value)
    pools = {
        key[3]: holding for key, holding in replay.inventory.items() if key[2] == "pool"
    }
    for pool, answer in expected["pools"].items():
        assert (pools[pool].units, pools[pool].principal) == (
            Fraction(answer["units"]),
            Fraction(answer["principal"]),
        )
    transactions = {row["txn_id"]: row["narration"] for row in tables["transactions"]}
    postings = {row["posting_id"]: row["txn_id"] for row in tables["postings"]}
    roots = {
        row["lot_id"]: {"pool-buy1": "L1", "pool-buy2": "L2", "fx-entry": "LEUR"}[
            text(transactions[postings[row["origin_posting_id"]]], "narration")
        ]
        for row in tables["lots"]
    }
    assert all(
        holding.units == 0
        for key, holding in replay.inventory.items()
        if key[2] == "lot"
    )
    for pool, contributors in expected["contributors"].items():
        lineage = allocation_ancestors(tables, entity=project.entity.value, target=pool)
        assert sorted(roots[lot] for lot in lineage & roots.keys()) == contributors
    (transit,) = [
        row for row in tables["inventory_pools"] if row["position_id"] == "transit-Q"
    ]
    assert transit["transfer_declaration_id"] == link.entry.revision_id.value
    prefix = replay_rows(
        tables, entity=project.entity.value, effective_date=date(2026, 1, 5)
    )
    pool_id = text(transit["pool_id"], "transit pool")
    held = prefix.inventory[project.entity.value, "transit-Q", "pool", pool_id]
    assert (held.units, held.principal) == (6, 72)
    assert pools[pool_id].units == 0
    (disposal,) = tables["disposals"]
    (released,) = [
        row
        for row in tables["inventory_changes"]
        if row["allocation_id"] == disposal["allocation_id"]
    ]
    proceeds, basis = (
        _value(disposal, "proceeds_total"),
        -_value(released, "principal_delta"),
    )
    answer = expected["disposal"]
    assert released["pool_id"] == "P"
    assert released["lot_id"] is None
    assert (proceeds, basis, proceeds - basis) == tuple(
        Fraction(answer[name]) for name in ("proceeds", "principal", "gross_result")
    )
    (converted,) = tables["component_conversions"]
    assert converted["component_kind"] == "principal"
    answer = expected["foreign_principal"]
    assert [
        _value(converted, field) for field in ("source_amount", "target_amount", "rate")
    ] == [Fraction(answer[field]) for field in ("source", "target", "rate")]
    assert [
        converted[field] for field in ("source_commodity_id", "target_commodity_id")
    ] == [answer["source_currency"], answer["target_currency"]]
    (foreign_root,) = [row for row in tables["lots"] if roots[row["lot_id"]] == "LEUR"]
    assert foreign_root["book_commodity_id"] == answer["source_currency"]
    assert any(
        row["record_kind"] == "component_conversions"
        and row["evidence_id"] == quote["evidence"][0]["id"]
        for row in tables["provenance"]
    )
    with pytest.raises(BeancountProjectionError, match="pooled_inventory"):
        ledger(project, tables)
    converted["rate_coefficient"] = "3"
    with pytest.raises(ContractError, match="conversion_quote_amount"):
        validate_projection(project, tables)


@pytest.mark.parametrize(
    "source_currency", [None, "Q"], ids=["missing-quote", "wrong-denomination"]
)
def test_pool_rejects_unproven_conversion_without_partial_entry(
    source_currency: str | None,
) -> None:
    value, extracts, quote = _pool_fixture(transfer=False)
    if source_currency is None:
        next(item["payload"] for item in value["declarations"] if item["key"] == "PFX")[
            "conversions"
        ].clear()
    else:
        quote["source_commodity_id"] = source_currency
    _, model = _run(value, extracts)
    (issue,) = inventory_issues(model.book)
    assert issue["code"] == "pool_component_conversion_invalid_or_missing"
    for table in (
        "transactions",
        "lots",
        "inventory_pools",
        "inventory_changes",
        "component_conversions",
    ):
        assert not model.tables[table]


def test_pool_rounds_converted_fees_and_consumes_the_exact_residual() -> None:
    value, extracts, _ = _pool_fixture(transfer=False, foreign_fees=True)
    for day in ("07", "08"):
        _transaction(
            value,
            f"foreign-sale-{day}",
            f"2026-01-{day}",
            [
                _leg("shares", "R", "-0.5", "principal", position="foreign-shares"),
                _leg("cash", "USD", "60", "cash", position="cash"),
            ],
        )
    project, model = _run(value, extracts)
    assert not [item for item in model.book.resolution.findings if item.blocking]
    tables = model.tables
    validate_projection(project, tables)
    prefix = replay_rows(
        tables, entity=project.entity.value, effective_date=date(2026, 1, 7)
    )
    key = project.entity.value, "foreign-shares", "pool", "PFX"
    first = prefix.inventory[key]
    assert (first.units, first.principal, first.expensed_fee) == (
        Fraction(1, 2),
        50,
        Fraction(1, 100),
    )
    closed = replay_rows(tables, entity=project.entity.value).inventory[key]
    assert (closed.units, closed.principal, closed.expensed_fee) == (0, 0, 0)
    (fees,) = [
        row
        for row in tables["component_conversions"]
        if row["component_kind"] == "expensed_fee"
    ]
    assert (_value(fees, "source_amount"), _value(fees, "target_amount")) == (
        Fraction(2, 100),
        Fraction(3, 100),
    )


def test_closed_pool_reopens_under_dated_revision_with_new_fee_evidence() -> None:
    value, _, _ = _pool_fixture(transfer=False, fee_method="none")
    source_project, extracts = history(())
    value["sources"] = source_project["sources"]
    revision = next(item for item in value["declarations"] if item["key"] == "PFX")
    successor = deepcopy(revision)
    revision["valid_to"] = successor["valid_from"] = "2026-01-08"
    successor["payload"]["conversions"] = []
    value["declarations"].append(successor)
    _transaction(
        value,
        "close-foreign",
        "2026-01-07",
        [
            _leg("shares", "R", "-1", "principal", position="foreign-shares"),
            _leg("cash", "USD", "110", "cash", position="cash"),
        ],
    )
    evidence = tuple(
        next(
            item["payload"]["evidence"]
            for item in source_project["declarations"]
            if item["key"] == "initial-cash"
        )
    )
    opening = _transaction(
        value,
        "reopen-foreign",
        "2026-01-08",
        [
            _leg("shares", "R", "1", "principal", position="foreign-shares"),
            _leg("equity", "USD", "-42", "principal", category="equity"),
        ],
        kind="opening",
        evidence=evidence,
    )
    _opening(
        value,
        opening,
        "shares",
        "foreign-shares",
        evidence,
        units="1",
        principal="42",
        acquired=None,
        origin="new-holding",
    )
    project, model = _run(value, extracts)
    assert not [item for item in model.book.resolution.findings if item.blocking]
    tables = model.tables
    validate_projection(project, tables)
    entity = project.entity.value
    key = entity, "foreign-shares", "pool", "PFX"
    closed = replay_rows(tables, entity=entity, effective_date=date(2026, 1, 7))
    assert closed.inventory[key].units == 0
    assert closed.inventory[key].expensed_fee is None
    reopened = replay_rows(tables, entity=entity).inventory[key]
    assert (reopened.units, reopened.principal, reopened.expensed_fee) == (1, 42, 0)
