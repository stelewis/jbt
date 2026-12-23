"""Typed declaration semantics beyond closed structural JSON validation."""

import json
from fractions import Fraction
from functools import lru_cache

from jbt.contracts.primitives import ContractError, require
from jbt.contracts.rules import validate_rule_assignments, validate_rule_matches
from jbt.contracts.schemas.declarations import declaration_schema
from jbt.contracts.schemas.engine import require_builtin
from jbt.contracts.schemas.journal import journal_entry_schema
from jbt.domain.journal import DecisionKind

_JOURNAL_KINDS = frozenset(DecisionKind)
# Child lists whose order is canonical identity, by declaration kind.
_ORDERED_CHILDREN = {
    "corporate_action": ("effects", ("effect_key",)),
    "account_adoption": ("opening", ("position_id",)),
    "opening_lot": ("fees", ("fee_key",)),
}
_CADENCE_RULES = {
    "irregular": ("explicit", "irregular_period_rule"),
    "monthly_cycle": ("monthly_cycle", "cycle_period_rule"),
}
_CALENDAR_RULE = ("calendar", "calendar_period_rule")


def validate_declaration(payload: object) -> None:
    """Validate one payload; snapshot-dependent references are checked later."""
    if not isinstance(payload, dict):
        code = "declaration_type"
        raise ContractError(code, "declaration")
    require(payload.get("schema_version") == 1, "schema_version", "declaration")
    kind = payload.get("kind")
    require(isinstance(kind, str), "declaration_kind", "declaration")
    if kind in _JOURNAL_KINDS:
        require_builtin(
            payload, journal_entry_schema, "journal_declaration_schema", "declaration"
        )
        return
    require(kind in _variants(), "declaration_kind", "declaration")
    require_builtin(
        payload,
        declaration_schema,
        "declaration_schema",
        "payload",
        definition=kind,
    )
    _require_sorted_lists(payload, "payload")
    if kind in _ORDERED_CHILDREN:
        field, keys = _ORDERED_CHILDREN[kind]
        _require_ordered(payload[field], keys, f"{kind}.{field}")
    if kind in _SEMANTICS:
        _SEMANTICS[kind](payload)


@lru_cache(maxsize=1)
def _variants() -> frozenset[str]:
    return frozenset(
        variant["$ref"].split("/")[-1] for variant in declaration_schema()["oneOf"]
    )


def _require_sorted_lists(value: object, location: str) -> None:
    """Require string sets to be sorted; record keys and values are ordered."""
    if isinstance(value, list):
        for item in value:
            _require_sorted_lists(item, location)
        if all(isinstance(item, str) for item in value) and not location.endswith(
            (".key", ".value")
        ):
            require(value == sorted(set(value)), "list_order_unique", location)
    elif isinstance(value, dict):
        for key, item in value.items():
            _require_sorted_lists(item, f"{location}.{key}")


def _require_ordered(items: list[dict], fields: tuple[str, ...], location: str) -> None:
    keys = [tuple(item[field] for field in fields) for item in items]
    require(keys == sorted(set(keys)), "child_order_unique", location)


def _exact(value: dict) -> Fraction:
    return Fraction(int(value["coefficient"]), 10 ** value["scale"])


def _account(payload: dict) -> None:
    opened, closed = payload["opened_date"], payload["closed_date"]
    start = payload["coverage_start_date"]
    require(
        opened is None or closed is None or opened <= closed,
        "account_lifecycle",
        "account",
    )
    require(
        start is None
        or (
            (opened is None or opened <= start) and (closed is None or start <= closed)
        ),
        "account_coverage_lifecycle",
        "account",
    )
    _expected_periods(payload)
    previous = None
    for period in payload["expected_periods"]:
        require(
            period["start"] <= period["end"] <= period["due"], "period_dates", "account"
        )
        require(
            previous is None or previous < period["start"], "period_overlap", "account"
        )
        previous = period["end"]


def _expected_periods(payload: dict) -> None:
    """Require the period rule to match the statement expectation."""
    periods, rule = payload["expected_periods"], payload["period_rule"]
    if not payload["statements_expected"]:
        require(rule == "none" and not periods, "account_no_periods", "account")
    else:
        require(
            rule != "none"
            and all(
                payload[field] is not None
                for field in (
                    "statement_cadence",
                    "civil_zone",
                    "coverage_start_date",
                )
            ),
            "account_expected_periods",
            "account",
        )
        expected, code = _CADENCE_RULES.get(
            payload["statement_cadence"], _CALENDAR_RULE
        )
        require(rule == expected, code, "account")
        require(
            bool(payload["coverage_basis_ids"]), "coverage_basis_required", "account"
        )
    if rule == "explicit":
        require(bool(periods), "explicit_periods", "account")
    else:
        require(not periods, "unused_periods", "account")


def _position(payload: dict) -> None:
    require(
        (payload["counterparty_id"] is None)
        == (payload["position_kind"] == "property"),
        "position_counterparty",
        "position",
    )
    require(
        (payload["measurement_kind"] == "quantity")
        == (payload["inventory_method"] == "quantity"),
        "quantity_inventory",
        "position",
    )
    if payload["measurement_kind"] != "quantity":
        require(
            payload["booking_declaration_id"] is not None,
            "position_booking",
            "position",
        )


def _assertion_scope(payload: dict) -> None:
    kind = "assertion_scope"
    require(_exact(payload["tolerance"]) >= 0, "nonnegative_tolerance", kind)
    require(
        bool(payload["position_ids"]) == (payload["selection"] == "positions"),
        "assertion_selection",
        kind,
    )
    if payload["measurement"] == "units":
        require(
            payload["quote_commodity_id"] is None and not payload["valuation_evidence"],
            "unit_assertion_valuation",
            kind,
        )
    else:
        require(
            payload["quote_commodity_id"] is not None
            and bool(payload["valuation_evidence"]),
            "value_assertion_valuation",
            kind,
        )


def _action_scope(payload: dict) -> None:
    selected = any(
        payload[name] for name in ("account_ids", "position_ids", "lot_ids", "pool_ids")
    )
    require(
        selected == (payload["selection"] == "explicit"),
        "action_scope_selection",
        "action_scope",
    )


def _pool(payload: dict) -> None:
    eligibility = payload["eligibility"]
    require(
        bool(eligibility["lot_ids"]) == (eligibility["mode"] == "listed_origins"),
        "pool_eligibility",
        "pool",
    )
    _require_ordered(
        payload["conversions"], ("lot_id", "component_kind"), "pool.conversions"
    )
    for quote in payload["conversions"]:
        require(
            _exact(quote["rate"]) > 0
            and quote["target_commodity_id"] == payload["book_commodity_id"]
            and quote["source_commodity_id"] != quote["target_commodity_id"],
            "pool_conversion_quote",
            "pool.conversions",
        )
        _require_ordered(quote["evidence"], ("kind", "id"), "pool.conversions.evidence")


def _fee_attribution(payload: dict) -> None:
    require(
        bool(payload["slices"]) == (payload["method"] in {"source", "explicit"}),
        "fee_slices",
        "fee_attribution",
    )
    for item in payload["slices"]:
        require(
            item["fee_source"]["table"] in {"postings", "declarations"}
            and item["target"]["table"] in {"lots", "disposals"},
            "fee_slice_target",
            "fee_attribution",
        )


def _commodity(payload: dict) -> None:
    _require_ordered(payload["symbols"], ("symbol_id",), "commodity.symbols")
    for symbol in payload["symbols"]:
        require(
            symbol["valid_to"] is None or symbol["valid_from"] < symbol["valid_to"],
            "validity_interval",
            "commodity.symbols",
        )


def _rule(payload: dict) -> None:
    validate_rule_assignments(payload)
    _require_ordered(payload["assignments"], ("field",), "rule.assignments")
    _require_ordered(payload["split"], ("child_key",), "rule.split")
    validate_rule_matches(payload)


def _authored_fact(payload: dict) -> None:
    if payload["fact_kind"] != "transaction":
        return
    for leg in payload["record"]["legs"]:
        components = leg.get("components", ())
        require(
            not components
            or (
                leg["leg_kind"] == "position"
                and leg["posting_role"] in {"principal", "cash"}
            ),
            "component_position_leg",
            "authored_fact.legs",
        )
        require(
            len({component["component_key"] for component in components})
            == len(components),
            "component_key_unique",
            "authored_fact.legs",
        )


_SEMANTICS = {
    "account": _account,
    "position": _position,
    "assertion_scope": _assertion_scope,
    "action_scope": _action_scope,
    "pool": _pool,
    "fee_attribution": _fee_attribution,
    "commodity": _commodity,
    "rule": _rule,
    "authored_fact": _authored_fact,
}


@lru_cache(maxsize=256)
def _check_declaration(text: str) -> None:

    def unique(pairs: list[tuple[str, object]]) -> dict:
        result = {}
        for key, value in pairs:
            require(key not in result, "json_duplicate_key", "payload")
            result[key] = value
        return result

    try:
        payload = json.loads(text, object_pairs_hook=unique)
    except (ValueError, TypeError) as error:
        if isinstance(error, ContractError):
            raise
        msg = "json_encoding"
        raise ContractError(msg, "payload") from error
    validate_declaration(payload)
    require(
        json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        == text,
        "canonical_payload_json",
        "payload",
    )


def decode_declaration(text: str) -> dict:
    """Validate retained bytes once and return an isolated mutable payload."""
    _check_declaration(text)
    return json.loads(text)
