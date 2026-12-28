"""Human-readable and JSON formatters for jbt CLI outputs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from jbt.app.reconcile import ReconciliationResult, ReconciliationStatus
from jbt.app.workflows import find_event
from jbt.checks.results import CheckStatus
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import LegKind
from jbt.model.booking.policy import Pool
from jbt.model.booking.records import posting_weights
from jbt.model.resolution import BlockedEvent

if TYPE_CHECKING:
    from jbt.app.build import BuildResult
    from jbt.app.extract import UnboundSection, UnsupportedItem
    from jbt.checks.coverage import CoverageOutcome, LifecycleViolation
    from jbt.checks.source import SourceCheckOutcome
    from jbt.model.events import Event


def _summary_reconciliations(
    reconciliations: tuple[ReconciliationResult, ...],
) -> dict[tuple[str, str], ReconciliationResult]:
    summary: dict[tuple[str, str], ReconciliationResult] = {}
    for item in reconciliations:
        key = (item.account, item.commodity)
        current = summary.get(key)
        if current is None:
            summary[key] = item
        elif current.status == ReconciliationStatus.FAIL:
            continue
        elif item.status == ReconciliationStatus.FAIL or (
            item.as_of is not None
            and (current.as_of is None or item.as_of >= current.as_of)
        ):
            summary[key] = item
    return summary


def _format_reconciliation_failure(item: ReconciliationResult) -> str:
    when = item.as_of.isoformat() if item.as_of else "?"
    exp = format_decimal(item.expected) if item.expected is not None else "?"
    src = f", source={item.source_ref}" if item.source_ref else ""
    label = f"  {item.account} ({item.commodity}, as_of={when}{src}): expected {exp}"
    if item.observed is None or item.difference is None:
        return f"{label}, cannot establish movement position or date on account basis"
    obs = format_decimal(item.observed)
    return f"{label}, observed {obs}, diff {format_decimal(item.difference)}"


def _format_source_check_failure(item: SourceCheckOutcome) -> str:
    span = (
        f"{item.opening_date.isoformat()}..{item.closing_date.isoformat()}"
        if item.opening_date is not None
        else item.closing_date.isoformat()
    )
    exp = format_decimal(item.expected)
    obs = format_decimal(item.observed) if item.observed is not None else "?"
    diff = format_decimal(item.difference) if item.difference is not None else "?"
    return (
        f"  {item.account.value} ({item.symbol}, {item.source_ref}, {span}): "
        f"expected {exp}, observed {obs}, diff {diff}"
    )


def _recon_badge(recon: ReconciliationResult | None, *, styled: bool = False) -> str:
    if recon is None or recon.status == ReconciliationStatus.UNVERIFIED:
        text = "[UNVERIFIED: no balance assertion]"
        return click.style(text, fg="yellow") if styled else text
    if recon.status == ReconciliationStatus.OK:
        text = f"[PASS as of {recon.as_of}]"
        return click.style(text, fg="green") if styled else text
    exp = format_decimal(recon.expected) if recon.expected else "?"
    text = (
        f"[FAIL expected {exp}, diff {format_decimal(recon.difference)}]"
        if recon.difference is not None
        else "[FAIL balance unavailable]"
    )
    return click.style(text, fg="red", bold=True) if styled else text


def _format_coverage_failure(item: CoverageOutcome) -> str:
    period = f"{item.period.start.isoformat()}..{item.period.end.isoformat()}"
    if item.gaps:
        gap_text = ", ".join(
            f"{gap.start.isoformat()}..{gap.end.isoformat()}" for gap in item.gaps
        )
        return (
            f"  {item.account.value} ({period}): {item.reason.value} [gaps: {gap_text}]"
        )
    if item.matching_statements is not None:
        return (
            f"  {item.account.value} ({period}): {item.reason.value} "
            f"[matching_statements={item.matching_statements}]"
        )
    return f"  {item.account.value} ({period}): {item.reason.value}"


def _format_lifecycle_violation(item: LifecycleViolation) -> str:
    when = item.when.isoformat() if item.when is not None else "unknown_date"
    return (
        f"  {item.account.value} ({item.identity.value}): "
        f"date {when} outside declared opened/closed interval"
    )


def _blocking_findings(result: BuildResult) -> tuple[str, ...]:
    return tuple(
        f"{f.code.value} ({f.scope.value})"
        for f in result.book.resolution.findings
        if f.blocking
    )


def _append_sections(
    lines: list[str],
    sections: tuple[tuple[str, list[str]], ...],
    *,
    blank_before: bool,
) -> None:
    for header, rows in sections:
        if rows:
            if blank_before:
                lines.append("")
            lines.append(header)
            lines.extend(rows)


def format_build_summary(result: BuildResult, *, styled: bool = False) -> str:
    """Render a human-readable build summary including all blocking conditions."""
    period = f"through {result.as_of}" if result.as_of else "without dated evidence"
    lines = [
        f"jbt build ({result.config.entity.value}) {period}",
        "",
        "Accounts:",
    ]
    recon_by_key = _summary_reconciliations(result.reconciliations)
    accounts = result.config.account_map()
    shown: set[tuple[str, str]] = set()
    for (acc_key, commodity), amount in sorted(result.account_totals.items()):
        shown.add((acc_key, commodity))
        name = accounts[acc_key].name if acc_key in accounts else acc_key
        badge = _recon_badge(recon_by_key.get((acc_key, commodity)), styled=styled)
        lines.append(
            f"  {name:<20} {format_decimal(amount):>12} {commodity:<6} {badge}"
        )
    for acc in result.config.accounts:
        key = (acc.key, acc.currency)
        if key not in shown:
            badge = _recon_badge(recon_by_key.get(key), styled=styled)
            lines.append(f"  {acc.name:<20} {'0':>12} {acc.currency:<6} {badge}")

    lines.append("")
    lines.append(
        f"Events: {len(result.book.resolution.events)}  |  "
        f"Uncategorized: {len(result.uncategorized)}  |  "
        f"Blocked: {len(result.book.resolution.blocked)}  |  "
        f"Stale fixes: {len(result.stale_corrections)}  |  "
        f"Stale transfers: {len(result.stale_transfers)}  |  "
        f"Stale docs: {len(result.stale_documents)}"
    )
    _append_sections(
        lines,
        (
            (
                "Stale corrections:",
                [
                    f"  {stale.correction_id} ({stale.txn_id}): {stale.reason}"
                    for stale in result.stale_corrections
                ],
            ),
            (
                "Stale transfers:",
                [
                    f"  {stale.transfer_id}: {stale.reason}"
                    for stale in result.stale_transfers
                ],
            ),
            (
                "Stale documents:",
                [
                    f"  {stale.doc_id} ({stale.target}): {stale.reason}"
                    for stale in result.stale_documents
                ],
            ),
            (
                "Unsupported source items:",
                [
                    f"  {item.source_ref} ({item.locator}): "
                    f"{item.family} - {item.reason}"
                    for item in result.unsupported
                ],
            ),
            (
                "Unbound source sections:",
                [
                    f"  {item.source_ref} ({item.section_id}, "
                    f"account={item.provider_account or '?'}): "
                    "re-import with --bind SECTION=ACCOUNT or SECTION=ignore"
                    for item in result.unbound_sections
                ],
            ),
            (
                "Source check failures:",
                [
                    _format_source_check_failure(item)
                    for item in result.source_checks
                    if item.status == CheckStatus.FAIL
                ],
            ),
            (
                "Reconciliation failures:",
                [
                    _format_reconciliation_failure(item)
                    for item in result.reconciliations
                    if item.status == ReconciliationStatus.FAIL
                ],
            ),
            (
                "Coverage gaps:",
                [
                    _format_coverage_failure(item)
                    for item in result.coverage
                    if item.status == CheckStatus.FAIL
                ],
            ),
            (
                "Lifecycle violations:",
                [
                    _format_lifecycle_violation(item)
                    for item in result.lifecycle_violations
                ],
            ),
            (
                "Blocking findings:",
                [f"  {finding}" for finding in _blocking_findings(result)],
            ),
        ),
        blank_before=True,
    )
    if not result.as_of_explicit and any(
        acc.coverage is not None for acc in result.config.accounts
    ):
        lines.extend(
            [
                "",
                (
                    "Note: --as-of not set; coverage evaluated through latest data "
                    f"date {result.as_of}. Pass --as-of YYYY-MM-DD to "
                    "check trailing missing statements."
                ),
            ]
        )
    return "\n".join(lines)


def _format_uncategorized(events: tuple[Event, ...]) -> list[str]:
    if not events:
        return []
    lines = [f"Uncategorized transactions ({len(events)}):"]
    for event in events:
        pos = next(
            (leg for leg in event.legs if leg.kind == LegKind.POSITION),
            event.legs[0],
        )
        desc = event.narration or event.description or ""
        acc = pos.account.value if pos.account else "?"
        amt = format_decimal(pos.amount)
        lines.append(
            f"  {event.identity.value}  {event.when.isoformat()}  "
            f"{acc:<12} {amt:>10} {pos.commodity.value:<4}  {desc}"
        )
    return lines


def format_review(result: BuildResult) -> str:
    """Render all items needing review, correction, or resolution."""
    lines: list[str] = []
    _append_sections(
        lines,
        (
            (
                "Stale corrections:",
                [
                    f"  {stale.correction_id}  {stale.txn_id}  {stale.reason}"
                    for stale in result.stale_corrections
                ],
            ),
            (
                "Stale transfers:",
                [
                    f"  {stale.transfer_id}  {stale.reason}"
                    for stale in result.stale_transfers
                ],
            ),
            (
                "Stale documents:",
                [
                    f"  {stale.doc_id}  {stale.target}  {stale.reason}"
                    for stale in result.stale_documents
                ],
            ),
            (
                "Unsupported source items:",
                [
                    f"  {item.source_ref}  {item.locator}  {item.family}: {item.reason}"
                    for item in result.unsupported
                ],
            ),
            (
                "Unbound source sections:",
                [
                    f"  {item.source_ref}  {item.section_id}  "
                    f"account={item.provider_account or '?'}"
                    for item in result.unbound_sections
                ],
            ),
            (
                "Source check failures:",
                [
                    _format_source_check_failure(item)
                    for item in result.source_checks
                    if item.status == CheckStatus.FAIL
                ],
            ),
            (
                "Reconciliation failures:",
                [
                    _format_reconciliation_failure(item)
                    for item in result.reconciliations
                    if item.status == ReconciliationStatus.FAIL
                ],
            ),
            (
                "Coverage gaps:",
                [
                    _format_coverage_failure(item)
                    for item in result.coverage
                    if item.status == CheckStatus.FAIL
                ],
            ),
            (
                "Lifecycle violations:",
                [
                    _format_lifecycle_violation(item)
                    for item in result.lifecycle_violations
                ],
            ),
            (
                "Blocking findings:",
                [f"  {finding}" for finding in _blocking_findings(result)],
            ),
            (
                "Blocked events:",
                [
                    f"  {event.identity.value}"
                    for event in result.book.resolution.blocked
                ],
            ),
        ),
        blank_before=False,
    )
    lines.extend(_format_uncategorized(result.uncategorized))
    if not lines:
        return "All clear: no uncategorized, blocked, or stale items."
    return "\n".join(lines)


def _format_event_slices(result: BuildResult, event: Event) -> list[str]:
    posting_ids = {event.leg_id(leg).value for leg in event.legs}
    changes = [c for c in result.book.changes if c.posting.value in posting_ids]
    if not changes:
        return []
    lines = ["", "Inventory slices:"]
    for ch in changes:
        kind = "pool" if isinstance(ch.asset, Pool) else "lot"
        acq = "" if isinstance(ch.asset, Pool) else f" acquired={ch.asset.acquired}"
        prin = (
            format_decimal(ch.components.principal)
            if ch.components.principal is not None
            else "?"
        )
        lines.append(
            f"  {kind} {ch.asset.identity.value[:12]}  {ch.kind.value:<10} "
            f"units={format_decimal(ch.units)}  principal={prin} "
            f"{ch.asset.currency.value}{acq}"
        )
    return lines


def format_show(result: BuildResult, txn_id: str) -> str:
    """Render detailed inspection output for a single transaction."""
    event = find_event(result, txn_id)
    if isinstance(event, BlockedEvent):
        references = {source.sha256: source.reference for source in result.sources}
        return "\n".join(
            [
                f"Blocked transaction: {event.identity.value}",
                *(
                    f"  {references[anchor.blob_digest]}  "
                    f"section {anchor.section.value}  {anchor.locator.value}"
                    for anchor in event.sources
                ),
            ]
        )
    lines = [
        f"Transaction: {event.identity.value}",
        f"Date:        {event.when.isoformat()} ({event.effective_role.value})",
        f"Kind/State:  {event.kind.value} / {event.state.value}",
        f"Review:      {event.review.value}",
    ]
    for label, value in (
        ("Payee:       ", event.payee),
        ("Narration:   ", event.narration),
        (
            "Source text: ",
            event.description if event.description != event.narration else None,
        ),
        ("Tags:        ", ", ".join(event.tags) if event.tags else None),
        (
            "Source ID:   ",
            event.selected_source.value if event.selected_source else None,
        ),
    ):
        if value:
            lines.append(f"{label}{value}")

    lines.extend(["", "Postings:"])
    postings = {event.leg_id(leg): leg for leg in event.legs}
    weights = posting_weights(w for w in result.book.weights if w.posting in postings)
    for pid, leg in postings.items():
        target = (
            f"account:{leg.account.value}"
            if leg.account is not None
            else f"category:{leg.category.value}"
            if leg.category is not None
            else "category:(unclassified)"
        )
        w_str = "".join(
            f"  [weight {format_decimal(amount)} {currency.value}]"
            for currency, amount in weights.get(pid, {}).items()
        )
        lines.append(
            f"  {leg.key.value:<14} {leg.role.value:<12} {target:<28} "
            f"{format_decimal(leg.amount):>10} {leg.commodity.value}{w_str}"
        )

    if event.matched_rules:
        lines.extend(["", "Matched rules:"])
        lines.extend(f"  {key.value}" for key in event.matched_rules)
    if event.corrections:
        lines.extend(["", "Applied corrections:"])
        lines.extend(f"  {name}" for name, _ in event.corrections)
    lines.extend(_format_event_slices(result, event))
    return "\n".join(lines)


def _serialize_unsupported(
    items: tuple[UnsupportedItem, ...],
) -> list[dict[str, str]]:
    return [
        {
            "source_ref": u.source_ref,
            "locator": u.locator,
            "family": u.family,
            "reason": u.reason,
        }
        for u in items
    ]


def _serialize_unbound(
    items: tuple[UnboundSection, ...],
) -> list[dict[str, str | None]]:
    return [
        {
            "source_ref": u.source_ref,
            "section_id": u.section_id,
            "provider_account": u.provider_account,
        }
        for u in items
    ]


def _serialize_coverage(
    item: CoverageOutcome, *, include_status: bool
) -> dict[str, object]:
    payload: dict[str, object] = {
        "account": item.account.value,
        "basis": item.basis.value,
        "start": item.period.start.isoformat(),
        "end": item.period.end.isoformat(),
    }
    if include_status:
        payload["status"] = item.status.value
    payload["reason"] = item.reason.value
    payload["gaps"] = [
        {"start": gap.start.isoformat(), "end": gap.end.isoformat()}
        for gap in item.gaps
    ]
    payload["matching_statements"] = item.matching_statements
    return payload


def _serialize_lifecycle(
    items: tuple[LifecycleViolation, ...],
) -> list[dict[str, str | None]]:
    return [
        {
            "account": item.account.value,
            "txn_id": item.identity.value,
            "when": item.when.isoformat() if item.when is not None else None,
            "status": item.status.value,
        }
        for item in items
    ]


def _serialize_source_check(item: SourceCheckOutcome) -> dict[str, object]:
    return {
        "source_ref": item.source_ref,
        "account": item.account.value,
        "symbol": item.symbol,
        "opening_date": item.opening_date.isoformat() if item.opening_date else None,
        "closing_date": item.closing_date.isoformat(),
        "status": item.status.value,
        "expected": format_decimal(item.expected),
        "observed": format_decimal(item.observed)
        if item.observed is not None
        else None,
        "difference": (
            format_decimal(item.difference) if item.difference is not None else None
        ),
    }


def _serialize_reconciliation(item: ReconciliationResult) -> dict[str, object]:
    return {
        "account": item.account,
        "commodity": item.commodity,
        "as_of": item.as_of.isoformat() if item.as_of else None,
        "status": item.status.value,
        "expected": format_decimal(item.expected)
        if item.expected is not None
        else None,
        "observed": format_decimal(item.observed)
        if item.observed is not None
        else None,
        "difference": (
            format_decimal(item.difference) if item.difference is not None else None
        ),
        "source_ref": item.source_ref,
    }


def build_json(result: BuildResult) -> dict[str, object]:
    """Serialize BuildResult into a machine-readable JSON object."""
    return {
        "entity": result.config.entity.value,
        "as_of": result.as_of.isoformat() if result.as_of else None,
        "ok": result.ok,
        "accounts": {
            f"{acc}:{comm}": format_decimal(amt)
            for (acc, comm), amt in result.account_totals.items()
        },
        "reconciliations": [
            _serialize_reconciliation(r) for r in result.reconciliations
        ],
        "source_checks": [_serialize_source_check(c) for c in result.source_checks],
        "uncategorized_count": len(result.uncategorized),
        "blocked_count": len(result.book.resolution.blocked),
        "stale_corrections": [
            {"id": s.correction_id, "txn_id": s.txn_id, "reason": s.reason}
            for s in result.stale_corrections
        ],
        "stale_transfers": [
            {"id": s.transfer_id, "reason": s.reason} for s in result.stale_transfers
        ],
        "stale_documents": [
            {"id": s.doc_id, "target": s.target, "reason": s.reason}
            for s in result.stale_documents
        ],
        "unsupported": _serialize_unsupported(result.unsupported),
        "unbound_sections": _serialize_unbound(result.unbound_sections),
        "coverage": [
            _serialize_coverage(c, include_status=True) for c in result.coverage
        ],
        "lifecycle_violations": _serialize_lifecycle(result.lifecycle_violations),
        "blocking_findings": list(_blocking_findings(result)),
    }


def review_json(result: BuildResult) -> dict[str, object]:
    """Serialize review items into a machine-readable JSON object."""
    return {
        "uncategorized": [e.identity.value for e in result.uncategorized],
        "blocked": [event.identity.value for event in result.book.resolution.blocked],
        "stale_corrections": [s.correction_id for s in result.stale_corrections],
        "stale_transfers": [s.transfer_id for s in result.stale_transfers],
        "stale_documents": [s.doc_id for s in result.stale_documents],
        "unsupported": _serialize_unsupported(result.unsupported),
        "unbound_sections": _serialize_unbound(result.unbound_sections),
        "source_check_failures": [
            _serialize_source_check(c)
            for c in result.source_checks
            if c.status == CheckStatus.FAIL
        ],
        "reconciliation_failures": [
            _serialize_reconciliation(r)
            for r in result.reconciliations
            if r.status == ReconciliationStatus.FAIL
        ],
        "coverage_failures": [
            _serialize_coverage(c, include_status=False)
            for c in result.coverage
            if c.status == CheckStatus.FAIL
        ],
        "lifecycle_violations": _serialize_lifecycle(result.lifecycle_violations),
        "blocking_findings": list(_blocking_findings(result)),
    }
