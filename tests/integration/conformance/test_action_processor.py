from __future__ import annotations

import json
from copy import deepcopy
from datetime import date
from fractions import Fraction
from typing import TYPE_CHECKING

import pytest
from tests.integration.conformance.corpus import exact, load_case
from tests.integration.conformance.reader import replay_rows
from tests.integration.conformance.test_booking_processor import (
    _authored_project,
    _configure,
    _declare,
    _descending_ordinals,
    _inventory_totals,
    _leg,
    _reviewed_decision,
    _run,
    _transaction,
    _value,
)
from tests.jbt.artifacts.snapshot_inputs import validate_projection
from tests.jbt.model.test_quantity import history, source

from jbt.artifacts.beancount import BeancountProjectionError
from jbt.contracts.validation import validate_source_sequence_directions
from jbt.domain.canonical import encode_json
from jbt.domain.identity import (
    AcquiredAnchor,
    AuthoredAnchor,
    Occurrence,
    child_id,
    event_id,
    source_record_digest,
)
from jbt.domain.ids import EntityId, RecordId, RecordKind, SemanticKey
from jbt.runtime.build import _derivations
from jbt.runtime.checks import retained_source_checks
from jbt.runtime.decisions import ActionSettlementRequest, OrderRequest
from jbt.runtime.outputs import ledger
from jbt.runtime.project import read_project
from jbt.runtime.resolution import ExtractInput

if TYPE_CHECKING:
    from tests.integration.conformance.reader import ReplayResult

    from jbt.domain.canonical import JsonValue
    from jbt.runtime.project import Project

pytestmark = pytest.mark.integration


def _action(  # noqa: PLR0913 - explicit independent action evidence
    project: dict,
    key: str,
    kind: str,
    when: str,
    *effects: dict[str, JsonValue],
    commodity: str = "Q",
    settlement: dict[str, JsonValue] | None = None,
) -> str:
    _declare(
        project,
        key,
        "corporate_action",
        event_key="fact",
        effective_date=when,
        timestamp_date=when,
        timestamp_local=None,
        timestamp_offset_minutes=None,
        timestamp_zone=None,
        timestamp_precision="date",
        timestamp_fraction_digits=None,
        action_kind=kind,
        commodity_id=commodity,
        announcement_date=None,
        record_date=None,
        payment_date=None,
        event_state="recognized",
        reason="Apply the independently stipulated synthetic action terms.",
        effects=[*sorted(effects, key=lambda row: str(row["effect_key"]))],
        settlement=settlement,
        evidence=[],
    )
    return event_id(
        EntityId(project["entity_id"]),
        Occurrence(AuthoredAnchor(SemanticKey(key)), SemanticKey("fact")),
    ).value


def _effect(
    key: str, kind: str, *, commodity: str = "Q", **terms: JsonValue
) -> dict[str, JsonValue]:
    return {
        **dict.fromkeys(
            (
                "resulting_commodity_id",
                "ratio_numerator",
                "ratio_denominator",
                "cash_per_unit",
                "cash_total",
                "cash_commodity_id",
                "basis_per_unit",
                "basis_total",
                "basis_commodity_id",
                "symbol_id",
                "scope_declaration_id",
            )
        ),
        "effect_key": key,
        "effect_kind": kind,
        "input_commodity_id": commodity,
        **terms,
    }


def _units(
    key: str,
    numerator: str,
    denominator: str = "1",
    *,
    commodity: str = "Q",
    output: str = "Q",
    **terms: JsonValue,
) -> dict[str, JsonValue]:
    return _effect(
        key,
        "units",
        commodity=commodity,
        resulting_commodity_id=output,
        ratio_numerator=exact(numerator),
        ratio_denominator=exact(denominator),
        **terms,
    )


def _basis(output: str, fraction: str, **terms: JsonValue) -> dict[str, JsonValue]:
    return _effect(
        f"{output}-basis",
        "basis",
        commodity="Q",
        basis_commodity_id="USD",
        output_effect_key=output,
        basis_fraction=exact(fraction),
        **terms,
    )


def _trade(project: dict, key: str, when: str, units: str, cash: str) -> None:
    _transaction(
        project,
        key,
        when,
        [
            _leg("shares", "Q", units, "principal", position="shares"),
            _leg("cash", "USD", cash, "cash", position="cash"),
        ],
    )


def _scope(project: dict, positions: list[str]) -> str:
    return _declare(
        project,
        "broker-scope",
        "action_scope",
        commodity_id="Q",
        selection="explicit",
        account_ids=[],
        position_ids=[*positions],
        lot_ids=[],
        pool_ids=[],
    )


def _new_commodity(
    project: dict, commodity: str, position: str, *, template: str = "shares"
) -> None:
    declarations = {item["key"]: item["payload"] for item in project["declarations"]}
    fields = deepcopy(
        declarations["share-commodity" if template == "shares" else "usd"]
    )
    fields.pop("schema_version")
    fields.pop("kind")
    fields.update(commodity_id=commodity, name=commodity)
    fields["symbols"][0].update(symbol=commodity, symbol_id=f"{commodity}-symbol")
    _declare(
        project,
        f"{commodity}-commodity",
        "commodity",
        valid_from=date(2025, 12, 31),
        **fields,
    )
    fields = {
        k: v
        for k, v in declarations[template].items()
        if k not in {"kind", "schema_version"}
    }
    fields.update(position_id=position, commodity_id=commodity)
    _declare(project, position, "position", **fields)
    if template == "shares":
        booking = next(
            item for item in project["declarations"] if item["key"] == "broker-book"
        )
        revised = {
            k: v
            for k, v in booking["payload"].items()
            if k not in {"kind", "schema_version"}
        }
        revised["position_ids"] = sorted([*revised["position_ids"], position])
        project["declarations"].remove(booking)
        revision = _declare(project, "broker-book", "booking", **revised)
        for item in project["declarations"]:
            if item["payload"].get("measurement_kind") == "cost":
                item["payload"]["booking_declaration_id"] = revision
    project["configuration"]["rendering"].append(
        {
            "entity_id": project["entity_id"],
            "sink": "beancount",
            "target": {"table": "positions", "key": [position]},
            "positive_name": f"Assets:Broker:{commodity}",
            "negative_name": None,
            "primary_date_role": "posted",
        }
    )


def _verify(project: Project, model: dict) -> tuple[dict, ReplayResult]:
    assert not [item for item in model["findings"] if item["blocking"]]
    tables = model["tables"]
    validate_projection(project, tables)
    _derivations(project, model["derivations"])
    return tables, replay_rows(tables, entity=project.entity.value)


def _extracted_split(extract: dict, companion: dict, clock: dict) -> dict:
    locator = "synthetic:split-terms"
    terms = _units("split", "2")
    for role in ("input", "resulting", "cash", "basis"):
        terms[f"{role}_commodity_token"] = terms.pop(f"{role}_commodity_id")
    return {
        **companion,
        "kind": "corporate_action",
        "record_locator": locator,
        "source_record_id": source_record_digest(
            AcquiredAnchor(
                extract["source_blob_digest"],
                SemanticKey(extract["source_scope_id"]),
                SemanticKey(companion["source_section"]),
                SemanticKey(locator),
            )
        ),
        "source_key": "split",
        "payload": {
            **clock,
            "commodity_token": "Q",
            "effective_date": clock["timestamp_date"],
            "announcement_date": None,
            "record_date": None,
            "payment_date": None,
            "status_token": None,
            "action_kind": "split",
            "effects": [terms],
        },
    }


def test_backdated_split_replays_lots_before_disposal() -> None:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    _trade(value, "buy", "2026-01-30", "10", "-100")
    _trade(value, "sell", "2026-02-20", "-5", "35")
    _action(value, "split", "split", "2026-02-01", _units("split", "4"))
    project, model = _run(value, extracts)
    tables, replay = _verify(project, model)
    units, principal = _inventory_totals(replay, "shares")
    assert (units, principal) == (35, Fraction(175, 2))
    (lot,) = tables["lots"]
    assert lot["parent_lot_id"] is None
    assert lot["acquisition_date"] == "2026-01-30"
    (sale,) = tables["disposals"]
    assert _value(sale, "proceeds_total") - (100 - principal) == Fraction(45, 2)


def test_mixed_merger_books_its_cash_and_replays_the_observed_settlement_once() -> None:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    _new_commodity(value, "R", "successor")
    cash = next(
        item["payload"] for item in value["declarations"] if item["key"] == "cash"
    )
    _declare(
        value,
        "receivable",
        "position",
        **{
            k: v
            for k, v in cash.items()
            if k not in {"kind", "schema_version", "position_id", "bindings"}
        },
        position_id="receivable",
        bindings=[
            {
                "source_scope_id": "bank-feed",
                "source_section": "internal-receivable",
                "source_position_key": "receivable",
            }
        ],
    )
    _trade(value, "buy", "2026-01-30", "10", "-100")
    scope = _scope(value, ["shares"])
    action = _action(
        value,
        "merger",
        "merger",
        "2026-02-02",
        _units("shares", "1", "2", output="R", scope_declaration_id=scope),
        _effect(
            "cash",
            "cash",
            cash_commodity_id="USD",
            cash_total=exact("40"),
            cash_position_id="receivable",
            scope_declaration_id=scope,
        ),
        _effect(
            "basis",
            "basis",
            basis_commodity_id="USD",
            basis_total=exact("70"),
            output_effect_key="shares",
            scope_declaration_id=scope,
        ),
        settlement={
            "declaration_key": "payment",
            "event_key": "fact",
            "posting_key": "deposit",
        },
    )
    declaration = next(
        item for item in value["declarations"] if item["key"] == "merger"
    )
    declaration["payload"]["payment_date"] = "2026-02-05"
    project, unpaid = _run(value, extracts)
    tables, replay = _verify(project, unpaid)
    assert replay.quantity_positions[project.entity.value, "receivable"] == 40
    assert not tables["links"]
    assert _inventory_totals(replay, "successor") == (5, 70)

    payment = _transaction(
        value,
        "payment",
        "2026-02-05",
        [
            _leg("deposit", "USD", "40", "cash", position="cash"),
            _leg("clear", "USD", "-40", "cash", position="receivable"),
        ],
    )
    project, model = _run(value, extracts)
    tables, replay = _verify(project, model)
    expected = load_case("mixed-merger").expected_answers
    assert _inventory_totals(replay, "successor") == (
        5,
        Fraction(expected["inventory"]["AR"]["principal"]),
    )
    (disposal,) = tables["disposals"]
    assert _value(disposal, "proceeds_total") == 40
    assert replay.quantity_positions[project.entity.value, "receivable"] == 0
    root, successor = sorted(tables["lots"], key=lambda row: row["commodity_id"])
    assert successor["parent_lot_id"] == root["lot_id"]
    assert successor["acquisition_date"] == root["acquisition_date"]

    deposit = child_id(
        RecordId(project.entity, RecordKind.EVENT, payment),
        RecordKind.LEG,
        SemanticKey("deposit"),
    )
    request = ActionSettlementRequest(action, deposit.value)
    duplicate = _reviewed_decision(model, request)
    _, duplicate_model = _run(value, extracts, (duplicate,))
    assert "action_settlement" in {
        item["code"] for item in duplicate_model["findings"] if item["blocking"]
    }

    declaration["payload"]["settlement"] = None
    source_project, extracts = history(
        (
            source(
                bank=(("payment", "20260205", 40),),
                card=(),
                bank_balance=40,
                card_balance=0,
            ),
        )
    )
    value["sources"] = source_project["sources"]
    value["declarations"] = [
        item for item in value["declarations"] if item["key"] != "payment"
    ]
    _, unreviewed = _run(value, extracts)
    assert not [item for item in unreviewed["findings"] if item["blocking"]]
    (observed,) = [
        row
        for row in unreviewed["tables"]["postings"]
        if row["position_id"] == "cash" and _value(row, "amount") == 40
    ]
    decision = _reviewed_decision(
        unreviewed, ActionSettlementRequest(action, observed["posting_id"])
    )
    project, model = _run(value, extracts, (decision,))
    tables, replay = _verify(project, model)
    (settlement,) = [
        row
        for row in tables["action_applications"]
        if row["application_role"] == "settlement"
    ]
    assert settlement["target_id"] == observed["posting_id"]
    assert {
        row["origin"]
        for row in tables["links"]
        if row["link_kind"] == "action_settlement"
    } == {"correction"}
    assert replay.quantity_positions[project.entity.value, "receivable"] == 0
    assert replay.quantity_positions[project.entity.value, "cash"] == -60

    declaration["payload"]["effects"][0]["basis_total"] = exact("75")
    _, changed = _run(value, extracts, (decision,))
    assert any(
        item["code"] == "correction_guard_failed"
        for item in changed["findings"]
        if item["blocking"]
    )


@pytest.mark.parametrize(
    ("acquired", "denominator", "fractional_cash", "retained", "proceeds"),
    [
        (("8", "80"), "5", None, (0, "0"), 0),
        (("8", "80"), "5", "25", (1, "50"), 15),
        (("8", "80"), "10", "25", (0, "0"), 20),
        (("6", "0.03"), "5", "25", (1, "0.03"), 5),
    ],
)
def test_reverse_split_requires_evidence_and_rounds_released_basis(
    acquired: tuple[str, str],
    denominator: str,
    fractional_cash: str | None,
    retained: tuple[int, str],
    proceeds: int,
) -> None:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    _trade(value, "buy", "2026-01-30", acquired[0], f"-{acquired[1]}")
    terms = [_units("reverse", "1", denominator, unit_increment=exact("1"))]
    if fractional_cash:
        terms.append(
            _effect(
                "cash",
                "cash",
                cash_commodity_id="USD",
                cash_per_unit=exact(fractional_cash),
                cash_position_id="cash",
            )
        )
    _action(value, "reverse", "reverse_split", "2026-02-01", *terms)
    project, model = _run(value, extracts)
    if fractional_cash is None:
        assert {item["code"] for item in model["findings"] if item["blocking"]} == {
            "action_terms"
        }
        return
    tables, replay = _verify(project, model)
    assert _inventory_totals(replay, "shares") == (retained[0], Fraction(retained[1]))
    (disposal,) = tables["disposals"]
    assert _value(disposal, "proceeds_total") == proceeds


@pytest.fixture(scope="module")
def unordered_action() -> tuple[dict, tuple[bytes, ...], Project, dict, str]:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    _trade(value, "prior-buy", "2026-01-02", "10", "-100")
    _trade(value, "same-day-buy", "2026-01-30", "5", "-25")
    action = _action(value, "split", "split", "2026-01-30", _units("split", "2"))
    project, blocked = _run(value, extracts)
    return value, extracts, project, blocked, action


@pytest.mark.parametrize("first", ["split", "buy"])
def test_same_day_action_requires_reviewed_order(
    first: str, unordered_action: tuple[dict, tuple[bytes, ...], Project, dict, str]
) -> None:
    value, extracts, project, blocked, action = unordered_action
    assert {item["code"] for item in blocked["findings"] if item["blocking"]} == {
        "missing_order"
    }
    buy = event_id(
        project.entity,
        Occurrence(AuthoredAnchor(SemanticKey("same-day-buy")), SemanticKey("fact")),
    )
    action_step = child_id(
        RecordId(project.entity, RecordKind.EVENT, action),
        RecordKind.STEP,
        SemanticKey("action"),
    )
    buy_step = child_id(buy, RecordKind.STEP, SemanticKey("acquisition"))
    before, after = (
        (buy_step, action_step) if first == "buy" else (action_step, buy_step)
    )
    decision = _reviewed_decision(blocked, OrderRequest(before.value, after.value))
    project, model = _run(value, extracts, (decision,))
    _, replay = _verify(project, model)
    other = "split" if first == "buy" else "buy"
    expected = load_case(f"ordering-{first}-{other}").expected_answers
    assert _inventory_totals(replay, "shares") == (
        Fraction(expected[f"same_day_{first}_then_{other}"]),
        125,
    )


@pytest.mark.parametrize(
    ("name", "ordinal", "movement"),
    [("split-then-buy", "9", 10), ("buy-then-split", "1", 15)],
)
def test_source_order_compares_companion_units_and_same_day_buy(
    name: str, ordinal: str, movement: int
) -> None:
    value, extracts = history(
        (
            source(
                bank=(("buy", "20260205", -50), ("split", "20260205", movement)),
                card=(),
                bank_balance=-50,
                card_balance=0,
            ),
        )
    )
    value["configuration"]["as_of"] = "2026-03-05"
    _configure(value, "expensed", "FIFO")
    _trade(value, "prior-buy", "2026-01-02", "10", "-100")
    retained = json.loads(extracts[-1])
    transactions = {
        record["source_key"]: record
        for record in retained["records"]
        if record["kind"] == "transaction"
    }
    buy = transactions["buy"]["payload"]
    buy["date_traded"] = "2026-02-05"
    (cash,) = buy["legs"]
    shares = {"commodity_token": "Q", "posting_role": "principal"}
    buy["legs"].insert(
        0, {**cash, **shares, "posting_key": "shares", "amount": exact("5")}
    )
    split = transactions["split"]
    split["payload"]["legs"][0].update(shares)
    clock = {
        key: val
        for key, val in split["payload"]["times"][0].items()
        if key != "date_role"
    }
    action = _extracted_split(retained, split, clock)
    retained["records"].append(action)
    _descending_ordinals(value, retained, {"buy": "5", "split": ordinal})
    extracts = (*extracts[:-1], encode_json(retained, integer_strings=False))
    project, model = _run(value, extracts)
    tables, replay = _verify(project, model)
    validate_source_sequence_directions(tables, [value["registries"]])
    (edge,) = [
        row
        for row in tables["book_step_dependencies"]
        if row["constraint_kind"] == "source_sequence"
    ]
    steps = {row["step_id"]: row["operation_kind"] for row in tables["book_steps"]}
    assert (steps[edge["before_step_id"]], steps[edge["after_step_id"]]) == (
        ("action", "acquisition")
        if name == "split-then-buy"
        else ("acquisition", "action")
    )
    expected = load_case(f"breadth/{name}").expected_answers
    assert _inventory_totals(replay, "shares") == (
        Fraction(expected["same_day_units"]),
        Fraction(expected["same_day_principal"]),
    )


@pytest.mark.parametrize(
    ("basis", "basis_total", "scope_position", "finding"),
    [
        (None, None, "shares", "action_terms"),
        ("0.1", None, "shares", "action_residual"),
        ("0.2", None, "other-shares", "action_scope"),
        ("0.2", "23", "shares", "action_basis"),
        ("0.2", "22", "shares", None),
    ],
)
def test_spinoff_requires_eligible_holdings_and_complete_per_origin_basis(
    basis: str | None,
    basis_total: str | None,
    scope_position: str,
    finding: str | None,
) -> None:
    value, extracts, _ = _authored_project("capitalized", "FIFO", retain_source=False)
    _new_commodity(value, "R", "successor")
    _trade(value, "first", "2026-01-28", "8", "-80")
    _trade(value, "second", "2026-01-29", "2", "-30")
    if finding is None:
        _transaction(
            value,
            "unrelated-buy",
            "2026-02-10",
            [
                _leg("other-shares", "Q", "2", "principal", position="other-shares"),
                _leg("card-cash", "USD", "-20", "cash", position="card-cash"),
            ],
        )
    scope = _scope(value, [scope_position])
    effects = [
        _units("parent", "1", scope_declaration_id=scope),
        _units("child", "1", "2", output="R", scope_declaration_id=scope),
        _basis("parent", "0.8", scope_declaration_id=scope),
    ]
    if basis is not None:
        effects.append(
            _basis(
                "child",
                basis,
                basis_total=exact(basis_total) if basis_total is not None else None,
                scope_declaration_id=scope,
            )
        )
    _action(value, "spinoff", "spinoff", "2026-02-10", *effects)
    project, model = _run(value, extracts)
    if finding is not None:
        assert {item["code"] for item in model["findings"] if item["blocking"]} == {
            finding
        }
        assert all(row["parent_lot_id"] is None for row in model["tables"]["lots"])
        return
    tables, replay = _verify(project, model)
    assert _inventory_totals(replay, "shares") == (10, 88)
    assert _inventory_totals(replay, "successor") == (5, 22)
    assert _inventory_totals(replay, "other-shares") == (2, 20)
    assert (
        len(
            {
                row["parent_lot_id"]
                for row in tables["lots"]
                if row["commodity_id"] == "R"
            }
        )
        == 2
    )


def test_stock_dividend_then_capital_exhaustion() -> None:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    _trade(value, "initial", "2026-01-30", "10", "-100")
    _action(
        value,
        "stock-dividend",
        "stock_dividend",
        "2026-02-01",
        _units("parent", "1"),
        _units("dividend", "1", "10"),
        _basis("parent", "0.9"),
        _basis("dividend", "0.1"),
    )
    _action(
        value,
        "basis-exhaustion",
        "return_of_capital",
        "2026-02-05",
        _effect(
            "cash",
            "cash",
            cash_commodity_id="USD",
            cash_per_unit=exact("10"),
            cash_position_id="cash",
        ),
    )
    project, model = _run(value, extracts)
    tables, replay = _verify(project, model)
    assert _inventory_totals(replay, "shares") == (11, 0)
    assert replay.quantity_positions[project.entity.value, "cash"] == 10
    assert sum(_value(row, "proceeds_total") for row in tables["disposals"]) == 100


def _corporate_variants_history(value: dict) -> tuple[str, str]:
    _trade(value, "acquire", "2026-01-02", "10", "-100")
    _trade(value, "sell", "2026-01-10", "-2", "22")
    _action(
        value, "reverse", "reverse_split", "2026-02-01", _units("reverse", "1", "5")
    )
    _action(
        value,
        "spinoff",
        "spinoff",
        "2026-02-10",
        _units("parent", "1"),
        _units("child", "1", "2", output="R"),
        _basis("parent", "0.75"),
        _basis("child", "0.25"),
    )
    capital = _action(
        value,
        "capital",
        "return_of_capital",
        "2026-03-01",
        _effect(
            "cash",
            "cash",
            cash_commodity_id="USD",
            cash_position_id="cash",
            cash_total=exact("20"),
            scope_declaration_id=_scope(value, ["shares"]),
        ),
    )
    dividend = _transaction(
        value,
        "dividend",
        "2026-03-10",
        [
            _leg("cash", "USD", "10", "cash", position="cash"),
            _leg("income", "USD", "-10", "principal", category="income"),
        ],
    )
    _trade(value, "reinvest", "2026-03-11", "0.5", "-10")
    return capital, dividend


def _currency_redenomination(value: dict, units: str) -> None:
    _new_commodity(value, "OLD", "old-cash", template="cash")
    _new_commodity(value, "NEW", "new-cash", template="cash")
    _transaction(
        value,
        "origin",
        "2026-04-01",
        [
            _leg("old", "OLD", units, "principal", position="old-cash"),
            _leg("equity", "OLD", str(-int(units)), "principal", category="equity"),
        ],
    )
    _action(
        value,
        "redenomination",
        "redenomination",
        "2026-04-02",
        _units("conversion", "1", "2", output="NEW", commodity="OLD"),
        commodity="OLD",
    )


def test_corporate_variants_match_independent_replay_oracle() -> None:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    value["configuration"]["as_of"] = "2026-05-02"
    _new_commodity(value, "R", "successor")
    share = next(
        item["payload"]
        for item in value["declarations"]
        if item["key"] == "share-commodity"
    )
    (previous,) = share["symbols"]
    previous["valid_to"] = "2026-05-01"
    share["symbols"].append(
        {
            **previous,
            "symbol_id": "renamed-share",
            "symbol": "Q-NEW",
            "valid_from": "2026-05-01",
            "valid_to": None,
        }
    )
    share["symbols"].sort(key=lambda alias: alias["symbol_id"])
    capital, dividend = _corporate_variants_history(value)
    _currency_redenomination(value, "20")
    rename = _action(
        value,
        "rename",
        "symbol_change",
        "2026-05-01",
        _effect("dated-symbol", "symbol", symbol_id="renamed-share"),
    )
    project, model = _run(value, extracts)
    tables, replay = _verify(project, model)
    expected = load_case("corporate-variants").expected_answers
    for position, alias in [("shares", "AQ"), ("successor", "AR")]:
        answer = expected["inventory"][alias]
        assert _inventory_totals(replay, position) == (
            Fraction(answer["units"]),
            Fraction(answer["principal"]),
        )
    for position, alias in [
        ("cash", "cash-A"),
        ("old-cash", "old-cash"),
        ("new-cash", "new-cash"),
    ]:
        assert replay.quantity_positions[project.entity.value, position] == Fraction(
            expected["positions"][alias]
        )
    (sale,) = tables["disposals"]
    released = -sum(
        _value(change, "principal_delta")
        for change in tables["inventory_changes"]
        if change["allocation_id"] == sale["allocation_id"]
    )
    assert released == Fraction(expected["released_principal"])
    assert _value(sale, "proceeds_total") - released == Fraction(
        expected["pre_action_gain"]
    )
    child = next(row for row in tables["lots"] if row["commodity_id"] == "R")
    assert child["acquisition_date"] == expected["original_acquisition_date"]
    parent = next(
        lot for lot in tables["lots"] if lot["lot_id"] == child["parent_lot_id"]
    )
    declared = {
        row["declaration_key"]: row["declaration_id"] for row in tables["declarations"]
    }
    citations = {
        (json.loads(row["record_id"])[0], row["evidence_id"])
        for row in tables["provenance"]
        if row["record_kind"] == "lots"
    }
    assert (parent["lot_id"], declared["acquire"]) in citations
    assert (child["lot_id"], declared["spinoff"]) in citations
    assert (child["lot_id"], declared["acquire"]) not in citations
    receipts = {
        row["txn_id"]: _value(row, "amount")
        for row in tables["postings"]
        if row["txn_id"] in {capital, dividend} and row["position_id"] == "cash"
    }
    assert receipts == {capital: Fraction(expected["return_of_capital"]), dividend: 10}
    assert not any(row["txn_id"] == rename for row in tables["postings"])
    assert b"Q-NEW" in ledger(project, tables)


def _quantity_action_project() -> tuple[dict, tuple[bytes, ...]]:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    value["configuration"]["as_of"] = "2026-04-03"
    position = next(
        item["payload"] for item in value["declarations"] if item["key"] == "shares"
    )
    position.update(
        measurement_kind="quantity",
        inventory_method="quantity",
        booking_declaration_id=None,
    )
    _transaction(
        value,
        "quantity-seed",
        "2026-02-01",
        [
            _leg("shares", "Q", "5", "principal", position="shares"),
            _leg("equity", "Q", "-5", "principal", category="equity"),
        ],
    )
    return value, extracts


def _withdraw(value: dict, key: str, units: str) -> None:
    _transaction(
        value,
        key,
        "2026-02-04",
        [
            _leg("shares", "Q", f"-{units}", "principal", position="shares"),
            _leg("equity", "Q", units, "principal", category="equity"),
        ],
    )


def test_quantity_actions_use_prior_units_without_inventing_cost() -> None:
    value, extracts = _quantity_action_project()
    _action(value, "quantity-split", "split", "2026-02-03", _units("split", "3"))
    _withdraw(value, "withdraw", "10")
    _currency_redenomination(value, "-20")
    project, model = _run(value, extracts)
    tables, replay = _verify(project, model)
    assert replay.quantity_positions[project.entity.value, "shares"] == 5
    assert replay.quantity_positions[project.entity.value, "old-cash"] == 0
    assert replay.quantity_positions[project.entity.value, "new-cash"] == -10
    assert not tables["lots"]
    with pytest.raises(BeancountProjectionError, match="quantity_split_requires_cost"):
        ledger(project, tables)


@pytest.mark.parametrize(
    ("withdrawals", "finding"),
    [(("3",), "property_negative_quantity"), (("1", "1"), "missing_order")],
)
def test_quantity_reductions_prove_availability_after_reverse_split(
    withdrawals: tuple[str, ...], finding: str
) -> None:
    value, extracts = _quantity_action_project()
    _action(
        value, "reverse", "reverse_split", "2026-02-03", _units("reverse", "1", "5")
    )
    for index, units in enumerate(withdrawals):
        _withdraw(value, f"withdraw-{index}", units)
    _, model = _run(value, extracts)
    assert {item["code"] for item in model["findings"] if item["blocking"]} == {finding}


def test_authored_actions_reject_dangling_evidence_and_out_of_date_aliases() -> None:
    value, extracts, _ = _authored_project("expensed", "FIFO", retain_source=False)
    declarations = {row["key"]: row["payload"] for row in value["declarations"]}
    declarations["share-commodity"]["symbols"][0]["valid_from"] = "2026-02-02"
    _action(value, "dangling", "split", "2026-02-01", _units("split", "2"))
    value["declarations"][-1]["payload"]["evidence"] = [
        {"kind": "declaration", "id": "0" * 64}
    ]
    _action(
        value,
        "early-alias",
        "symbol_change",
        "2026-02-01",
        _effect("dated-symbol", "symbol", symbol_id="share-symbol"),
    )
    _, model = _run(value, extracts)
    assert sorted(item["code"] for item in model["findings"] if item["blocking"]) == [
        "action_evidence",
        "action_terms",
    ]
    assert not model["tables"]["corporate_actions"]


@pytest.mark.parametrize(
    ("stated", "evidence", "expected"),
    [
        (None, "terms", "not_evaluable"),
        ("10", "outside", "not_evaluable"),
        ("10", "direct", "pass"),
        ("10", "companion", "pass"),
        ("9", "companion", "fail"),
        ("9", "conflict", "not_evaluable"),
    ],
)
def test_extracted_action_terms_do_not_supply_source_movement(
    stated: str | None,
    evidence: str,
    expected: str,
) -> None:
    value, extracts = history(
        (
            source(
                bank=(("buy", "20260130", -100),),
                card=(),
                bank_balance=0,
                card_balance=0,
            ),
        )
    )
    _configure(value, "expensed", "FIFO")
    retained = json.loads(extracts[-1])
    fill = next(
        record for record in retained["records"] if record["kind"] == "transaction"
    )
    payload = fill["payload"]
    payload["date_traded"] = "2026-01-30"
    (cash,) = payload["legs"]
    shares = {
        **cash,
        "posting_role": "principal",
        "posting_key": "shares",
        "commodity_token": "Q",
        "amount": exact("10"),
    }
    payload["legs"].insert(0, shares)
    section = next(
        item
        for item in retained["source_scope"]["sections"]
        if item["section_id"] == fill["source_section"]
    )
    movement, closing = section["evidence_parts"]
    point = next(
        record
        for record in retained["records"]
        if record["record_locator"] in closing["record_locators"]
    )

    def identifier(locator: str) -> str:
        return source_record_digest(
            AcquiredAnchor(
                retained["source_blob_digest"],
                SemanticKey(retained["source_scope_id"]),
                SemanticKey(section["section_id"]),
                SemanticKey(f"synthetic:{locator}"),
            )
        )

    closing_q = {
        **point["payload"]["observations"][0],
        "commodity_token": "Q",
        "observation_key": "shares",
        "amount": exact("20"),
    }
    point["payload"]["observations"].append(closing_q)
    opening = deepcopy(point)
    opening.update(
        record_locator="synthetic:opening-position",
        source_record_id=identifier("opening-position"),
    )
    opening["payload"].update(
        {key: value for key, value in movement["start"].items() if key != "raw_value"},
        date="2026-01-01",
        observations=[{**closing_q, "amount": exact("0")}],
    )
    section["evidence_parts"].append(
        {
            **closing,
            "part_key": "opening",
            "point": movement["start"],
            "record_locators": ["synthetic:opening-position"],
        }
    )
    retained["records"].append(opening)

    clock = {key: val for key, val in payload["times"][0].items() if key != "date_role"}
    clock["timestamp_date"] = "2026-01-31"
    action = _extracted_split(retained, fill, clock)
    retained["records"].append(action)
    movement["record_locators"].append("synthetic:split-terms")
    if stated is not None and evidence == "direct":
        action["payload"]["legs"] = [{**shares, "amount": exact(stated)}]
    if stated is not None and evidence != "direct":
        retained["records"].append(
            {
                **fill,
                "record_locator": "synthetic:split-units",
                "source_record_id": identifier("split-units"),
                "source_key": "split",
                "payload": {
                    **payload,
                    "date_posted": "2026-01-31",
                    "date_traded": None,
                    "times": [{"date_role": "posted", **clock}],
                    "legs": [{**shares, "amount": exact(stated)}],
                },
            }
        )
        if evidence in {"companion", "conflict"}:
            movement["record_locators"].append("synthetic:split-units")
    if evidence == "conflict":
        action["payload"]["legs"] = [{**shares, "amount": exact("10")}]
    extracts = (*extracts[:-1], encode_json(retained, integer_strings=False))
    if evidence in {"terms", "direct"} or (evidence == "companion" and stated == "9"):
        project, model = _run(value, extracts)
    else:
        project = read_project(encode_json(value, integer_strings=False))
        model = None
    inputs = tuple(
        ExtractInput(selection, content)
        for selection, content in zip(project.sources, extracts, strict=True)
    )
    (check,) = [
        check
        for check in retained_source_checks(project, inputs)
        if check.key.value.endswith(f":{point['source_record_id']}:Q")
    ]
    assert check.status.value == expected
    if model is None:
        return
    if stated == "9":
        assert any(
            item["code"] == "action_units" and item["blocking"]
            for item in model["findings"]
        )
    else:
        tables, replay = _verify(project, model)
        assert _inventory_totals(replay, "shares") == (20, 100)
        assert len(tables["corporate_actions"]) == 1
