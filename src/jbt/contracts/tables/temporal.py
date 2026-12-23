"""Time bundles, validity intervals, and symbol resolution over time."""

import re
from typing import TYPE_CHECKING

from jbt.contracts.primitives import ContractError, require
from jbt.contracts.tables.snapshot import Snapshot, in_table

if TYPE_CHECKING:
    from jbt.contracts.catalog import Row

_MAX_OFFSET_MINUTES = 1439
_CLOCKS = {
    "minute": r"([01][0-9]|2[0-3]):[0-5][0-9]",
    "second": r"([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]",
    "fractional_second": r"([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]\.[0-9]+",
}
_TIME_FIELDS = (
    "timestamp_date",
    "timestamp_local",
    "timestamp_offset_minutes",
    "timestamp_zone",
    "timestamp_precision",
    "timestamp_fraction_digits",
)

_event_time_rule = in_table("event_times")
_account_rule = in_table("accounts")


def _time(row: Row, location: str) -> None:
    if "timestamp_date" not in row or all(row[name] is None for name in _TIME_FIELDS):
        return
    precision = row["timestamp_precision"]
    bundled = row["timestamp_date"] is not None and precision is not None
    require(bundled, "time_bundle", location)
    local, offset, digits = (
        row["timestamp_local"],
        row["timestamp_offset_minutes"],
        row["timestamp_fraction_digits"],
    )
    if precision == "date":
        date_only = local is None and offset is None and digits is None
        require(date_only, "date_only_time", location)
        return
    require(
        isinstance(local, str) and re.fullmatch(_CLOCKS[precision], local) is not None,
        "time_precision",
        location,
    )
    require(
        offset is None or -_MAX_OFFSET_MINUTES <= offset <= _MAX_OFFSET_MINUTES,
        "time_offset",
        location,
    )
    if precision == "fractional_second":
        exact = type(digits) is int and digits == len(local.split(".")[1])
        require(exact, "time_fraction_digits", location)
    else:
        require(digits is None, "time_fraction_digits", location)


def validate_intervals(snapshot: Snapshot) -> None:
    """Require coherent time bundles, validity intervals, and lifecycles."""
    for name, rows in snapshot.tables.items():
        for row in rows:
            _time(row, name)
            if row.get("valid_from") is not None and row["valid_to"] is not None:
                require(row["valid_from"] < row["valid_to"], "validity_interval", name)
    for row in snapshot.tables["accounts"]:
        if row["opened_date"] is not None and row["closed_date"] is not None:
            ordered = row["opened_date"] <= row["closed_date"]
            _account_rule(ordered, "account_lifecycle")
        if row["statements_expected"]:
            expected = ("statement_cadence", "civil_zone", "coverage_start_date")
            stated = all(row[field] is not None for field in expected)
            _account_rule(stated, "statement_expectation")


def validate_event_times(snapshot: Snapshot) -> None:
    """Require stated event times to agree with the dates they refine."""
    for row in snapshot.tables["event_times"]:
        key = (row["entity_id"], row["record_id"])
        records = snapshot.indexes[row["record_kind"]]
        _event_time_rule(key in records, "record_reference")
        target = records[key]
        valued = row["time_mode"] == "value"
        _event_time_rule(
            (row["timestamp_date"] is not None) == valued, "event_time_mode"
        )
        if valued and row["date_role"] not in {"occurred", "initiated"}:
            field = f"date_{row['date_role']}"
            effective = target[field]
            if (
                row["record_kind"] == "postings"
                and target[f"{field}_mode"] == "inherit"
            ):
                effective = snapshot.ref("transactions", target, "txn_id")[field]
            _event_time_rule(effective == row["timestamp_date"], "event_time_date")


def validate_symbol_resolution(snapshot: Snapshot) -> None:
    """Reject a symbol that could name two commodities at the same time."""
    for symbols in snapshot.grouped("commodity_symbols", "symbol").values():
        for index, left in enumerate(symbols):
            for right in symbols[index + 1 :]:
                if _collides(left, right):
                    code = "ambiguous_commodity_symbol"
                    raise ContractError(code, "commodity_symbols")


def _collides(left: Row, right: Row) -> bool:
    if left["commodity_id"] == right["commodity_id"] or any(
        left[field] is not None
        and right[field] is not None
        and left[field] != right[field]
        for field in ("source_scope_id", "exchange")
    ):
        return False
    return (left["valid_to"] is None or right["valid_from"] < left["valid_to"]) and (
        right["valid_to"] is None or left["valid_from"] < right["valid_to"]
    )
