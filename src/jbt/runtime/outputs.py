"""Render and independently validate outputs from one resolved record."""

from collections import defaultdict
from dataclasses import asdict
from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.artifacts.beancount.policy import BeancountPolicy, DirectiveLifetime
from jbt.artifacts.beancount.render import render_beancount
from jbt.artifacts.documents import PositionQuantity
from jbt.artifacts.projection import (
    capitalized_postings,
    projected_amount,
    unknown_openings,
)
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import document, objects, text
from jbt.domain.numbers import ExactDecimal
from jbt.domain.quantity import total
from jbt.runtime.declarations import (
    AccountDeclaration,
    AdoptionDeclaration,
    CategoryDeclaration,
    CommodityDeclaration,
    PositionDeclaration,
)
from jbt.runtime.posting_dates import movement_date_value

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jbt.artifacts.documents import PriorSummary
    from jbt.runtime.declarations import DimensionDeclaration
    from jbt.runtime.project import Project


def _lifetime(
    project: Project, kind: type[DimensionDeclaration], identifier: str
) -> DirectiveLifetime:
    selected = tuple(
        item for item in project.of(kind) if item.identity.value == identifier
    )
    require(bool(selected), "render_lifetime_required", identifier)
    declaration = min(selected, key=lambda d: d.validity.start or date.min)
    ledger_start = project.configuration.get("beancount_start")
    start = declaration.validity.start
    if ledger_start is not None:
        floor = date.fromisoformat(text(ledger_start, "beancount_start"))
        start = max(start or date.min, floor)
    closed = None
    if isinstance(declaration, PositionDeclaration):
        account = _rendered_account(project, declaration)
        if account.opened_date is not None:
            start = max(start or date.min, account.opened_date)
        require(
            account.closed_date != date.max, "render_close_date_overflow", "position"
        )
        if account.closed_date is not None:
            closed = account.closed_date + timedelta(days=1)
    if start is None:
        code = "render_lifetime_required"
        raise ContractError(code, identifier)
    return DirectiveLifetime(declaration.revision.value, start, closed)


def _rendered_account(
    project: Project, position: PositionDeclaration
) -> AccountDeclaration:
    """The account revision governing a position at the horizon."""
    accounts = tuple(
        item
        for item in project.of(AccountDeclaration)
        if item.identity == position.account_id
    )
    require(bool(accounts), "render_account_missing", "position")
    known = tuple(
        item
        for item in accounts
        if item.validity.start is None or item.validity.start <= project.as_of
    )
    require(bool(known), "render_account_policy_unavailable", "position")
    latest = max(item.validity.start or date.min for item in known)
    applicable = tuple(
        item for item in known if (item.validity.start or date.min) == latest
    )
    require(len(applicable) == 1, "render_account_policy_unavailable", "position")
    return applicable[0]


def ledger(
    project: Project, tables: Mapping[str, Sequence[Mapping[str, object]]]
) -> bytes:
    """Require the real ledger loader to accept the complete projection."""
    from beancount import loader  # noqa: PLC0415

    positions: dict[str, str] = {}
    categories: dict[str, str] = {}
    notes: dict[str, str] = {}
    roles: set[str] = set()
    for mapping in objects(project.configuration["rendering"], "rendering"):
        require(
            mapping["sink"] == "beancount" and mapping["negative_name"] is None,
            "rendering_unsupported",
            "rendering",
        )
        roles.add(text(mapping["primary_date_role"], "primary_date_role"))
        target = document(mapping["target"])
        keys = target["key"]
        require(isinstance(keys, list) and len(keys) == 1, "render_target", "rendering")
        if not isinstance(keys, list):
            code = "render_target"
            raise ContractError(code, "rendering")
        identifier = text(keys[0], "render_target")
        require(
            target["table"] in {"positions", "categories", "transactions"},
            "render_target",
            identifier,
        )
        names = (
            positions
            if target["table"] == "positions"
            else notes
            if target["table"] == "transactions"
            else categories
        )
        require(identifier not in names, "duplicate_render_target", identifier)
        names[identifier] = text(mapping["positive_name"], "render_name")
    global_aliases: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for symbol in tables["commodity_symbols"]:
        if symbol["source_scope_id"] is None:
            global_aliases[text(symbol["commodity_id"], "commodity")].append(
                (str(symbol["valid_from"] or ""), text(symbol["symbol"], "symbol"))
            )
    commodity_symbols = {}
    commodity_ids = [
        text(row["commodity_id"], "commodity") for row in tables["commodities"]
    ]
    for identifier in commodity_ids:
        aliases = global_aliases[identifier]
        first = min((start for start, _ in aliases), default=None)
        symbols = {symbol for start, symbol in aliases if start == first}
        require(len(symbols) <= 1, "render_symbol_ambiguous", identifier)
        if symbols:
            commodity_symbols[identifier] = next(iter(symbols))
    require(roles in ({"posted"}, {"traded"}), "render_date_policy", "beancount")
    policy = BeancountPolicy(
        entity_id=project.entity.value,
        date_role="traded" if roles == {"traded"} else "posted",
        position_accounts=positions,
        category_accounts=categories,
        commodity_symbols=commodity_symbols,
        position_lifetimes={
            key: _lifetime(project, PositionDeclaration, key) for key in positions
        },
        category_lifetimes={
            key: _lifetime(project, CategoryDeclaration, key) for key in categories
        },
        commodity_lifetimes={
            identifier: _lifetime(project, CommodityDeclaration, identifier)
            for identifier in commodity_ids
        },
        note_accounts=notes,
    )
    output = render_beancount(tables, policy=policy)
    _, errors, _ = loader.load_string(output)
    require(not errors, "ledger_validation_failed", "beancount")
    return output.encode("utf-8")


def _quantities(
    tables: Mapping[str, Sequence[Mapping[str, object]]],
) -> dict[str, PositionQuantity]:
    unknown = unknown_openings(tables)
    recognized = {
        r["txn_id"] for r in tables["transactions"] if r["event_state"] == "recognized"
    }
    values: dict[str, list[ExactDecimal]] = defaultdict(list)
    for row in tables["postings"]:
        if row["txn_id"] not in recognized or row["leg_kind"] != "position":
            continue
        key = text(row["position_id"], "position_id")
        values[key].append(projected_amount(row))
    return {
        key: PositionQuantity(
            text(row["account_id"], "account_id"),
            text(row["commodity_id"], "commodity_id"),
            None if key in unknown else total(values[key]),
        )
        for row in tables["positions"]
        if (key := text(row["position_id"], "position_id")) in values
    }


def _summary_flows(
    tables: Mapping[str, Sequence[Mapping[str, object]]],
) -> tuple[
    dict[tuple[str, str], list[ExactDecimal]],
    dict[tuple[str, str], list[ExactDecimal]],
    dict[tuple[str, str], list[ExactDecimal]],
    dict[tuple[str, str, str], list[ExactDecimal]],
    dict[tuple[str, str | None], list[ExactDecimal]],
    set[str],
]:
    monthly: dict[tuple[str, str], list[ExactDecimal]] = defaultdict(list)
    initialization: dict[tuple[str, str], list[ExactDecimal]] = defaultdict(list)
    movement: dict[tuple[str, str], list[ExactDecimal]] = defaultdict(list)
    flows: dict[tuple[str, str, str], list[ExactDecimal]] = defaultdict(list)
    uncategorized: dict[tuple[str, str | None], list[ExactDecimal]] = defaultdict(list)
    uncategorized_events: set[str] = set()
    transactions = {row["txn_id"]: row for row in tables["transactions"]}
    step_dates = {
        row["step_id"]: row["effective_date"] for row in tables.get("book_steps", ())
    }
    capitalized = capitalized_postings(tables["fee_allocations"])
    accounts_by_event: dict[str, set[str]] = defaultdict(set)
    for row in tables["postings"]:
        if row["leg_kind"] == "position":
            accounts_by_event[text(row["txn_id"], "txn")].add(
                text(row["account_id"], "account")
            )
    for posting in tables["postings"]:
        event = transactions[posting["txn_id"]]
        if (
            event["event_state"] != "recognized"
            or posting["posting_id"] in capitalized
            or posting["posting_role"] == "book_result"
        ):
            continue
        effective_date = (
            step_dates.get(posting.get("step_id"))
            if event["event_kind"] == "opening"
            else movement_date_value(posting, event)
        )
        require(
            effective_date is not None,
            "summary_posting_date_required",
            text(posting["posting_id"], "posting_id"),
        )
        month = text(effective_date, "date_posted")[:7]
        value = projected_amount(posting)
        commodity = text(posting["commodity_id"], "commodity")
        if posting["leg_kind"] == "boundary":
            if posting["category_id"] is None:
                accounts = accounts_by_event[text(posting["txn_id"], "txn")]
                account = next(iter(accounts)) if len(accounts) == 1 else None
                uncategorized[(commodity, account)].append(value)
                uncategorized_events.add(text(posting["txn_id"], "txn"))
            else:
                flows[
                    (month, text(posting["category_id"], "category"), commodity)
                ].append(value)
            continue
        key = (month, text(posting["position_id"], "position"))
        monthly[key].append(value)
        if event["event_kind"] == "opening":
            initialization[key].append(value)
        else:
            movement[key].append(value)
    return monthly, initialization, movement, flows, uncategorized, uncategorized_events


def _changes(
    current: Mapping[str, PositionQuantity],
    baseline: PriorSummary | None,
) -> list[dict[str, object]]:
    previous = baseline.quantities if baseline else {}
    zero = ExactDecimal("0", 0, None)
    changes: list[dict[str, object]] = []
    for key in sorted(current.keys() | previous.keys()):
        old, new = previous.get(key), current.get(key)
        identity = current[key] if key in current else previous[key]
        require(
            old is None
            or new is None
            or (old.account, old.commodity) == (new.account, new.commodity),
            "incompatible_summary_position",
            key,
        )
        before = old.amount if old else zero
        after = new.amount if new else zero
        changes.append(
            {
                "position_id": key,
                "account_id": identity.account,
                "commodity_id": identity.commodity,
                "before": asdict(before) if old and before is not None else None,
                "after": asdict(after) if new and after is not None else None,
                "change": asdict(
                    after.rational().subtract(before.rational()).exact_decimal()
                )
                if baseline is not None and before is not None and after is not None
                else None,
                "opening_known": after is not None,
            }
        )
    return changes


def _monthly_periods(
    project: Project,
    tables: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    monthly: dict[tuple[str, str], list[ExactDecimal]],
    initialization: dict[tuple[str, str], list[ExactDecimal]],
    movement: dict[tuple[str, str], list[ExactDecimal]],
) -> list[dict[str, object]]:
    periods: list[dict[str, object]] = []
    unknown = unknown_openings(tables)
    zero = ExactDecimal("0", 0, None)
    as_of = project.as_of.isoformat()
    last = project.as_of
    require(
        all(month <= as_of[:7] for month, _ in monthly), "summary_horizon", "summary"
    )
    accounts = {a["account_id"]: a for a in tables["accounts"]}
    adoptions = {
        item.account_id.value: item.start_date.isoformat()
        for item in project.of(AdoptionDeclaration)
        if item.applies(last)
    }
    for position in tables["positions"]:
        identifier = text(position["position_id"], "position")
        account = accounts[position["account_id"]]
        months = tuple(f"{month}-01" for month, p in monthly if p == identifier)
        adoption = adoptions.get(position["account_id"])
        start_date = (
            adoption or account["coverage_start_date"] or account["opened_date"]
        )
        if start_date is None and not months:
            continue
        scope_start = text(start_date, "summary start") if start_date else min(months)
        first = date.fromisoformat(
            scope_start if adoption is not None else min((scope_start, *months))
        )
        known_opening = identifier not in unknown
        running = zero
        for index in range(
            first.year * 12 + first.month - 1, last.year * 12 + last.month
        ):
            year, month_index = divmod(index, 12)
            month = f"{year:04d}-{month_index + 1:02d}"
            key = (month, identifier)
            start = total((running, *initialization[key]))
            movements = tuple(movement[key])
            credited = total(v for v in movements if int(v.coefficient) > 0)
            debits = total(v for v in movements if int(v.coefficient) < 0)
            running = total((running, *monthly[key]))
            if month < scope_start[:7]:
                continue
            periods.append(
                {
                    "month": month,
                    "account_id": position["account_id"],
                    "position_id": identifier,
                    "commodity_id": position["commodity_id"],
                    "opening": asdict(start) if known_opening else None,
                    "credits": asdict(credited),
                    "debits": asdict(debits),
                    "closing": asdict(running) if known_opening else None,
                }
            )
    return periods


def summary(
    project: Project,
    tables: Mapping[str, Sequence[Mapping[str, object]]],
    *,
    checks: Sequence[dict[str, object]],
    baseline: PriorSummary | None,
    journal_state: Mapping[str, object] | None = None,
) -> dict[str, object]:
    """Keep the comparison context explicit and currencies unaggregated."""
    monthly, initialization, movement, flows, uncategorized, uncategorized_events = (
        _summary_flows(tables)
    )
    require(
        baseline is None or baseline.entity == project.entity.value,
        "incompatible_summary_entity",
        "summary.json",
    )
    changes = _changes(_quantities(tables), baseline)
    periods = _monthly_periods(
        project,
        tables,
        monthly=monthly,
        initialization=initialization,
        movement=movement,
    )
    transit = {
        p["position_id"] for p in tables["positions"] if p["purpose"] == "in_transit"
    }
    return {
        "schema_version": 1,
        "entity_id": project.entity.value,
        "as_of": project.configuration["as_of"],
        "comparison_baseline": baseline.descriptor_digest if baseline else None,
        "journal": journal_state,
        "monthly_quantities": periods,
        "transit_balances": [
            period for period in periods if period["position_id"] in transit
        ],
        "category_flows": [
            {
                "month": month,
                "category_id": category,
                "commodity_id": commodity,
                "amount": asdict(total(tuple(values))),
            }
            for (month, category, commodity), values in sorted(flows.items())
        ],
        "changes": changes,
        "review": {
            "unreviewed_events": sum(
                row["review_state"] == "unreviewed" for row in tables["transactions"]
            ),
            "uncategorized_events": len(uncategorized_events),
            "pending_events": sum(
                row["event_state"] == "pending" for row in tables["transactions"]
            ),
            "blocked_records": 0,
        },
        "uncategorized_work": [
            {
                "commodity_id": commodity,
                "account_id": account,
                "attribution": "account" if account is not None else "unattributed",
                "leg_count": len(values),
                "amount": asdict(total(values)),
            }
            for (commodity, account), values in sorted(
                uncategorized.items(),
                key=lambda item: (item[0][0], item[0][1] or ""),
            )
        ],
        "checks": list(checks),
    }
