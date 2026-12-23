"""Check published table facts, never model internals."""

import json
from collections import defaultdict
from datetime import date, timedelta
from typing import TYPE_CHECKING

from jbt.artifacts.projection import (
    model_balance_assertions,
    projected_amount,
    unknown_openings,
)
from jbt.checks.coverage import (
    Cadence,
    Claim,
    ExpectedPeriod,
    Movement,
    Period,
    Policy,
    coverage_checks,
    lifecycle_checks,
)
from jbt.checks.model import (
    ModelEvidence,
    ProjectedAssertion,
    ProjectedBalance,
    ProjectedPosition,
    ProjectedPosting,
    ProjectedTransfer,
    ProjectedTransferMember,
)
from jbt.checks.results import Measurement, ScopeKind
from jbt.contracts.primitives import require
from jbt.contracts.values import boolean, nullable_text, strings, text
from jbt.domain.ids import SemanticKey
from jbt.domain.quantity import EventState, LegKind
from jbt.domain.time import TimeRole, is_midnight
from jbt.runtime.declarations import AccountDeclaration
from jbt.runtime.posting_dates import movement_date_value, posting_date_value

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jbt.checks.results import Check
    from jbt.runtime.project import Project

type Row = Mapping[str, object]
type Tables = Mapping[str, Sequence[Row]]


def coverage_roles(project: Project) -> dict[str, TimeRole]:
    """Resolve each configured evidence basis to its calendar role."""
    return {basis.basis_id: basis.date_role for basis in project.coverage_bases}


def _key(value: object) -> SemanticKey:
    return SemanticKey(text(value, "check.identifier"))


def _date(value: object) -> date | None:
    return None if value is None else date.fromisoformat(text(value, "account.date"))


def _postings(
    tables: Tables, basis_roles: Mapping[str, TimeRole]
) -> tuple[ProjectedPosting, ...]:
    transactions = {r["txn_id"]: r for r in tables["transactions"]}
    other_roles = sorted(set(basis_roles.values()) - {TimeRole.POSTED})

    def posting(row: Row) -> ProjectedPosting:
        event = transactions[row["txn_id"]]

        def when(role: TimeRole) -> date | None:
            return _date(posting_date_value(row, event, role.value))

        return ProjectedPosting(
            _key(row["txn_id"]),
            _key(row["position_id"]) if row["position_id"] else None,
            _key(row["commodity_id"]),
            projected_amount(row),
            EventState(text(event["event_state"], "event_state")),
            LegKind(text(row["leg_kind"], "leg_kind")),
            _key(row["category_id"]) if row.get("category_id") else None,
            when(TimeRole.POSTED),
            identity=_key(row["posting_id"]),
            opening=event.get("event_kind") == "opening",
            other_dates=tuple((role, when(role)) for role in other_roles),
        )

    return tuple(map(posting, tables["postings"]))


def _assertions(
    tables: Tables,
    basis_roles: Mapping[str, TimeRole],
    positions: tuple[ProjectedPosition, ...],
) -> tuple[ProjectedAssertion, ...]:
    scopes = {row["scope_id"]: row for row in tables.get("assertion_scopes", ())}
    balances: dict[object, list[ProjectedBalance]] = defaultdict(list)
    for row in tables.get("balances", ()):
        balances[row["assertion_set_id"]].append(
            ProjectedBalance(
                _key(row["position_id"]) if row["position_id"] else None,
                _key(row["commodity_id"]),
                projected_amount(row),
            )
        )
    results = []
    for row in model_balance_assertions(tables):
        scope = scopes[row["scope_id"]]
        selected = tuple(
            p
            for p in positions
            if p.account.value == scope["account_id"]
            and (
                scope["selection"] == "account_all"
                or p.identity.value in strings(scope["position_ids"], "position_ids")
            )
        )
        when = date.fromisoformat(text(row["date"], "assertion.date"))
        if row["assertion_kind"] == "closing":
            when += timedelta(days=1)
        local = nullable_text(row.get("timestamp_local"), "assertion.timestamp_local")
        basis = text(scope["coverage_basis"], "assertion.coverage_basis")
        require(basis in basis_roles, "assertion_coverage_basis", "model-checks")
        results.append(
            ProjectedAssertion(
                _key(row["assertion_set_id"]),
                _key(scope["account_id"]),
                ScopeKind(text(scope["scope_kind"], "scope_kind")),
                Measurement(text(scope["measurement"], "measurement")),
                when,
                boolean(row["is_complete"], "is_complete"),
                selected,
                tuple(balances[row["assertion_set_id"]]),
                local is None or is_midnight(local),
                basis_roles[basis],
            )
        )
    return tuple(results)


def _required_occurrences(tables: Tables) -> tuple[SemanticKey, ...]:
    """Eligible source records that state a participation status."""
    sources = {r["source_record_id"]: r for r in tables.get("source_records", ())}
    required = set()
    for row in tables.get("observations", ()):
        if (
            row["field_name"] != "source.status"
            or row["record_kind"] != "source_records"
        ):
            continue
        record = json.loads(text(row["record_id"], "record_id"))[0]
        source = sources[record]
        if source["ignored_reason"] is None and source["model_eligible"] is True:
            required.add(_key(record))
    return tuple(sorted(required, key=lambda k: k.value))


def _transfers(tables: Tables) -> tuple[ProjectedTransfer, ...]:
    links: dict[str, list[Row]] = defaultdict(list)
    for row in tables.get("links", ()):
        links[text(row["link_id"], "link_id")].append(row)
    return tuple(
        ProjectedTransfer(
            SemanticKey(identifier),
            tuple(
                ProjectedTransferMember(
                    _key(row["member_id"]),
                    text(row["member_role"], "member_role"),
                    text(row["member_kind"], "member_kind"),
                )
                for row in sorted(
                    rows,
                    key=lambda row: (
                        row["member_role"],
                        row["member_kind"],
                        row["member_id"],
                    ),
                )
            ),
            all(
                row["link_kind"] == "transfer" and row["origin"] == "correction"
                for row in rows
            ),
        )
        for identifier, rows in sorted(links.items())
        if any(row["link_kind"] == "transfer" for row in rows)
    )


def decode_model_evidence(
    tables: Tables, basis_roles: Mapping[str, TimeRole]
) -> ModelEvidence:
    """Project table grains into typed immutable check inputs."""
    unknown = unknown_openings(tables)
    positions = tuple(
        ProjectedPosition(
            _key(p["position_id"]),
            _key(p["account_id"]),
            _key(p["commodity_id"]),
            text(p["purpose"], "purpose"),
            opening_known=p["position_id"] not in unknown,
        )
        for p in tables["positions"]
    )
    return ModelEvidence(
        _assertions(tables, basis_roles, positions),
        _postings(tables, basis_roles),
        _required_occurrences(tables),
        tuple(_key(r["source_record_id"]) for r in tables.get("event_support", ())),
        positions,
        _transfers(tables),
    )


def _account_policies(
    project: Project, bases: Mapping[str, TimeRole]
) -> tuple[Policy, ...]:
    results = []
    for account in project.of(AccountDeclaration):
        selected = account.coverage_basis_ids
        require(set(selected) <= bases.keys(), "account_coverage_basis", account.key)
        results.append(
            Policy(
                account.account_id,
                SemanticKey(account.revision.value),
                account.validity.start,
                account.validity.end,
                account.opened_date,
                account.closed_date,
                account.coverage_start_date,
                Cadence(text(account.statement_cadence, "cadence"))
                if account.statements_expected
                else None,
                tuple((SemanticKey(basis), bases[basis]) for basis in selected),
                account.publication_lag_days,
                tuple(
                    ExpectedPeriod(
                        Period(period.start, period.end + timedelta(days=1)),
                        period.due,
                    )
                    for period in account.expected_periods
                ),
                account.cycle_end_day,
                account.closing_tolerance_days or 0,
            )
        )
    return tuple(results)


def _claims(tables: Tables) -> tuple[Claim, ...]:
    """Complete, current coverage claims of current statements."""
    statements = {row["statement_id"]: row for row in tables["statements"]}
    return tuple(
        Claim(
            _key(row["statement_id"]),
            _key(statements[row["statement_id"]]["account_id"]),
            _key(row["coverage_basis"]),
            TimeRole(text(row["date_role"], "date_role")),
            Period(
                date.fromisoformat(text(row["period_start"], "period_start")),
                date.fromisoformat(text(row["period_end"], "period_end")),
            ),
        )
        for row in tables["statement_coverage"]
        if row["is_complete"]
        and not row["is_eclipsed"]
        and not statements[row["statement_id"]]["is_eclipsed"]
    )


def _account_movements(tables: Tables) -> tuple[Movement, ...]:
    """Recognized and pending movements, dated for account lifecycle."""
    positions = {
        row["position_id"]: _key(row["account_id"]) for row in tables["positions"]
    }
    initiated = {
        _key(row["record_id"]): date.fromisoformat(
            text(row["timestamp_date"], "timestamp_date")
        )
        for row in tables["event_times"]
        if row["record_kind"] == "transactions"
        and row["date_role"] == "initiated"
        and row["time_mode"] == "value"
    }
    transactions = {row["txn_id"]: row for row in tables["transactions"]}
    step_dates = {
        row["step_id"]: row["effective_date"] for row in tables.get("book_steps", ())
    }
    return tuple(
        Movement(
            _key(posting["posting_id"]),
            positions[posting["position_id"]],
            _date(
                step_dates.get(
                    posting.get("step_id"), movement_date_value(posting, event)
                )
                if event.get("event_kind") == "opening"
                else movement_date_value(posting, event)
            )
            if event["event_state"] == EventState.RECOGNIZED
            else initiated.get(_key(event["txn_id"]))
            or _date(event["date_authorized"]),
        )
        for posting in tables["postings"]
        if posting["position_id"] in positions
        and (event := transactions[posting["txn_id"]])["event_state"]
        in {EventState.RECOGNIZED, EventState.PENDING}
    )


def projected_account_checks(project: Project, tables: Tables) -> tuple[Check, ...]:
    """Always expose due coverage and enforce account lifecycle independently."""
    policies = _account_policies(project, coverage_roles(project))
    return (
        *coverage_checks(policies, _claims(tables), horizon=project.as_of),
        *lifecycle_checks(policies, _account_movements(tables)),
    )
