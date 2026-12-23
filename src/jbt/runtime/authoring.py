"""Lower working identities, policy, and facts to the sealed machine contract."""

# Exception arguments are stable codes, not message formatting.
# ruff: noqa: EM101

from __future__ import annotations

from typing import TYPE_CHECKING

from jbt.artifacts.integrity import decode_document
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import document, objects, strings, text
from jbt.domain.identity import AuthoredAnchor, Occurrence, event_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.observations.model import BalanceAssertion
from jbt.runtime.classification import SOURCE_TEXT_FIELDS
from jbt.runtime.project_files import read_project_file
from jbt.runtime.record import (
    Record,
    closed,
    currency,
    instrument_sides,
    matches_section,
    read_record,
    section_currencies,
    section_records,
)
from jbt.runtime.working_actions import corporate_action
from jbt.runtime.working_policy import lower_policies, output_policy
from jbt.runtime.working_values import (
    BASES,
    AccountPolicy,
    Declarations,
    Evidence,
    Row,
    by_key,
)
from jbt.runtime.working_values import day as _day
from jbt.runtime.working_values import number as _number
from jbt.runtime.working_values import position_id as _position_id
from jbt.storage.acquisition import read_receipt

if TYPE_CHECKING:
    from datetime import date
    from pathlib import Path

    from jbt.domain.canonical import JsonValue
    from jbt.runtime.inputs import ImporterSelector

_OPENING_EQUITY = "opening-equity"


def _read_optional(root: Path, name: str) -> Row | None:
    try:
        payload = read_project_file(root, name)
    except FileNotFoundError:
        return None
    value = document(decode_document(payload, name))
    require(
        type(value.get("schema_version")) is int and value["schema_version"] == 1,
        "working_schema",
        name,
    )
    return value


def _adoption_key(account: str) -> str:
    return f"{account}:adoption"


def _opening_selection(
    evidence: Evidence,
    record: Record,
    account: str,
    value: Row,
    policy: AccountPolicy,
) -> Row:
    if "amount" in value:
        field = "currency" if "currency" in value else "instrument"
        closed(value, f"{field} amount evidence", "manual opening")
        commodity = value[field]
        amount = _number(value["amount"], "opening amount")
        if field == "currency":
            commodity = currency(commodity, "opening currency")
            require(commodity in policy.currencies, "opening_cash_unknown", account)
        elif commodity is not None:
            instrument = text(commodity, "instrument")
            require(instrument in policy.holdings, "opening_holding_unknown", account)
            if policy.holdings[instrument].get("side") == "short":
                coefficient = text(amount["coefficient"], "opening amount")
                require(
                    coefficient == "0" or coefficient.startswith("-"),
                    "short_opening_sign",
                    account,
                )
        else:
            commodity = record.account_id(account)["currency"]
        proof = evidence.archived(value["evidence"])
        return {
            "position_id": _position_id(account, text(commodity, "opening commodity")),
            "amount": amount,
            "accession_id": proof["id"],
        }
    closed(value, "receipt section locator observation", "opening evidence")
    pin, section, bound = evidence.resolve(value, point=True)
    scope = bound.context.source_scope_id
    identifier = section.ref.section_id
    require(
        record.binding(scope, identifier) == account,
        "opening_account_mismatch",
        account,
    )
    row = next(
        (
            item
            for item in section_records(bound, identifier)
            if item.locator == pin["locator"]
            and isinstance(item.payload, BalanceAssertion)
        ),
        None,
    )
    if row is None or not isinstance(row.payload, BalanceAssertion):
        raise ContractError("opening_observation_not_found", account)
    observation = text(value["observation"], "observation")
    matches = [item for item in row.payload.holdings if item.key == observation]
    require(len(matches) == 1, "opening_observation_not_found", account)
    (item,) = matches
    token = item.commodity
    commodity = (
        token if token in section_currencies(section) else record.alias(scope, token)
    )
    return {
        "position_id": _position_id(account, text(commodity, "instrument alias")),
        "source_record_id": bound.record_id(identifier, row.locator),
        "observation_key": observation,
    }


def _opening_lot(
    declarations: Declarations,
    evidence: Evidence,
    value: Row,
    *,
    policies: dict[str, AccountPolicy],
    adopted: dict[str, str],
) -> None:
    closed(
        value,
        "kind id account instrument acquired units currency principal fees evidence",
        "opening lot",
    )
    account = text(value["account"], "account")
    instrument = text(value["instrument"], "instrument")
    identifier = SemanticKey(text(value["id"], "lot identity")).value
    if (
        account not in adopted
        or (holding := policies[account].holdings.get(instrument)) is None
        or holding["measurement"] != "cost"
    ):
        raise ContractError("opening_lot_requires_cost_adoption", identifier)
    code = currency(value["currency"], "lot currency")
    require(
        code in policies[account].currencies,
        "opening_lot_currency",
        identifier,
    )
    acquired = _day(value["acquired"], "lot acquisition date")
    require(acquired < adopted[account], "opening_lot_after_opening", identifier)
    fees: list[JsonValue] = []
    seen = set()
    for fee in objects(value["fees"], "opening fees"):
        closed(fee, "kind amount", "opening fee")
        key = SemanticKey(text(fee["kind"], "fee kind")).value
        require(key not in seen, "opening_fee_duplicate", identifier)
        seen.add(key)
        fees.append(
            {
                "fee_key": key,
                "amount": {
                    "amount": _number(fee["amount"], "opening fee amount"),
                    "commodity_id": code,
                },
                "treatment": holding["acquisition_fees"],
            }
        )
    position = _position_id(account, instrument)
    event = event_id(
        EntityId(declarations.entity),
        Occurrence(
            AuthoredAnchor(SemanticKey(_adoption_key(account))), SemanticKey("opening")
        ),
    )
    declarations.add(
        f"opening-lot:{identifier}",
        "opening_lot",
        opening_txn_id=event.value,
        posting_key=position,
        origin_key=identifier,
        position_id=position,
        units=_number(value["units"], "lot units"),
        acquisition_date=acquired,
        principal={
            "amount": _number(value["principal"], "lot principal"),
            "commodity_id": code,
        },
        fees=fees,
        fees_complete=True,
        broker_lot_id=None,
        book_commodity_id=code,
        evidence=[evidence.archived(value["evidence"])],
    )


def _facts(
    declarations: Declarations,
    evidence: Evidence,
    record: Record,
    value: Row,
    policies: dict[str, AccountPolicy],
) -> set[str]:
    facts = objects(value["facts"], "facts")
    adopted: dict[str, str] = {}
    lots = []
    actions = []
    for fact in facts:
        kind = fact.get("kind")
        if kind == "corporate_action":
            actions.append(fact)
            continue
        if kind == "opening_lot":
            lots.append(fact)
            continue
        require(kind == "adoption", "working_fact_kind", "facts.json")
        closed(fact, "kind account start opening", "adoption")
        account = text(fact["account"], "account")
        require(account in policies, "account_policy_required", account)
        require(account not in adopted, "adoption_ambiguous", account)
        start = adopted[account] = _day(fact["start"], "adoption.start")
        opening = sorted(
            (
                _opening_selection(evidence, record, account, item, policies[account])
                for item in objects(fact["opening"], "adoption.opening")
            ),
            key=lambda row: text(row["position_id"], "opening position"),
        )
        declarations.add(
            _adoption_key(account),
            "account_adoption",
            account_id=account,
            start_date=start,
            opening=[*opening],
            offset_category_id=_OPENING_EQUITY,
        )
    for lot in by_key(tuple(lots), "id", "opening lot").values():
        _opening_lot(
            declarations,
            evidence,
            lot,
            policies=policies,
            adopted=adopted,
        )
    for action in by_key(tuple(actions), "id", "corporate action").values():
        corporate_action(
            declarations,
            evidence,
            action,
            policies=policies,
            adopted=adopted,
        )
    return set(adopted)


def _comparison_pin(evidence: Evidence, value: object, *, point: bool) -> Row:
    row = document(value)
    field = "locator" if point or "locator" in row else "part_key"
    closed(row, f"receipt section {field}", "comparison evidence")
    pin, _, _ = evidence.resolve(row, point=point)
    return pin


def _comparisons(
    evidence: Evidence,
    record: Record,
    policies: dict[str, AccountPolicy],
    value: object,
) -> list[JsonValue]:
    comparisons: list[JsonValue] = []
    for identifier, row in by_key(
        objects(value, "comparisons"), "id", "comparison"
    ).items():
        field = "currency" if "currency" in row else "instrument"
        closed(
            row,
            f"id kind required account {field} start end opening closing movements",
            "comparison",
        )
        account = text(row["account"], "account")
        target = record.account_id(account)
        require(account in policies, "account_policy_required", account)
        policy = policies[account]
        instrument = row.get("instrument")
        if field == "currency":
            commodity = currency(row["currency"], "comparison currency")
            require(
                commodity in policy.currencies,
                "comparison_cash_unknown",
                identifier,
            )
        elif instrument is None:
            commodity = text(target["currency"], "currency")
        else:
            commodity = text(instrument, "instrument")
            require(
                commodity in policy.holdings, "comparison_holding_unknown", identifier
            )
        comparisons.append(
            {
                "id": identifier,
                "kind": row["kind"],
                "required": row["required"],
                "account": account,
                "position": _position_id(account, commodity)
                if instrument is not None
                else None,
                "commodity": commodity,
                "basis": policy.basis,
                "start": _day(row["start"], "comparison start"),
                "end": _day(row["end"], "comparison end"),
                "opening": _comparison_pin(evidence, row["opening"], point=True)
                if row["opening"] is not None
                else None,
                "closing": _comparison_pin(evidence, row["closing"], point=True)
                if row["closing"] is not None
                else None,
                "movements": [
                    _comparison_pin(evidence, movement, point=False)
                    for movement in objects(row["movements"], "comparison movements")
                ],
            }
        )
    return comparisons


def _verify_selected_accounts(
    record: Record,
    evidence: Evidence,
    policies: dict[str, AccountPolicy],
    adopted: set[str],
) -> None:
    for reference, (receipt, accepted) in evidence.receipts.items():
        bound = evidence.extract(reference)
        scope = text(receipt.source_scope_id, "scope")
        found = {
            section.ref.section_id: section for section in bound.extraction.sections
        }
        for section in accepted:
            require(section in found, "source_section_missing", reference)
            account = text(record.binding(scope, section), "confirmed account")
            require(account in adopted, "account_adoption_required", account)
            target = record.account_id(account)
            codes = section_currencies(found[section])
            require(
                matches_section(target, found[section])
                and set(codes).issubset(policies[account].currencies),
                "section_account_mismatch",
                reference,
            )
            for token, sides in instrument_sides(
                section_records(bound, section), codes
            ).items():
                alias = record.alias(scope, token)
                holdings = policies[account].holdings
                require(alias in holdings, "holding_policy_required", account)
                holding = holdings[text(alias, "instrument")]
                require(
                    sides == ({"short"} if holding.get("side") == "short" else {None}),
                    "holding_side_mismatch",
                    account,
                )


def resolve_record(
    root: Path, *, as_of: date, select: ImporterSelector
) -> dict[str, object]:
    """Compile the selected record into the project used for replay."""
    record = read_record(root)
    policies: Row | None = _read_optional(root, "policy.json")
    facts: Row | None = _read_optional(root, "facts.json")
    if policies is None:
        policies = {"schema_version": 1, "accounts": []}
    if facts is None:
        facts = {"schema_version": 1, "facts": [], "comparisons": []}
    require(
        {"schema_version", "accounts"}
        <= policies.keys()
        <= {"schema_version", "accounts", "beancount", "categories", "rules"},
        "working_fields",
        "policy.json",
    )
    closed(facts, "schema_version facts comparisons", "facts.json")
    receipts = {
        reference: (read_receipt(root, reference), accepted)
        for reference, selection in sorted(record.accepted.items())
        if (accepted := strings(selection, "accepted sections"))
    }
    selected = select(
        tuple(
            sorted(
                {
                    text(receipt.importer_id, "importer")
                    for receipt, _ in receipts.values()
                }
            )
        ),
    )
    declarations = Declarations(record.entity)
    evidence = Evidence(root, receipts, selected)
    policy = lower_policies(declarations, record, policies)
    adopted = _facts(declarations, evidence, record, facts, policy)
    comparisons = _comparisons(evidence, record, policy, facts["comparisons"])
    _verify_selected_accounts(record, evidence, policy, adopted)
    return {
        "schema_version": 1,
        "entity_id": record.entity,
        "documents": sorted(evidence.documents),
        "sources": [
            {"accession_id": receipt.accession_id, "sections": list(accepted)}
            for receipt, accepted in receipts.values()
        ],
        "declarations": declarations.rows,
        "reconciliation": comparisons,
        "configuration": {
            "schema_version": 1,
            "as_of": as_of.isoformat(),
            "source_authority": [],
            **output_policy(policies, record.entity),
            "declaration_source_order": ["project.json"],
        },
        "registries": {
            "schema_version": 1,
            "observation_fields": [
                {
                    "field_name": field,
                    "value_type": "text",
                    "units": "none",
                    "payload_schema": None,
                }
                for field in SOURCE_TEXT_FIELDS
            ],
            "status_mappings": [],
            "source_sequences": [],
            "coverage_bases": [
                {
                    "basis_id": basis,
                    "date_role": role,
                    "balance_view": view,
                    "opening_boundary": "before_first",
                    "closing_boundary": "after_last",
                    "measurement": "units",
                    "quote_commodity_id": None,
                }
                for basis, (role, view) in BASES.items()
            ],
        },
    }
