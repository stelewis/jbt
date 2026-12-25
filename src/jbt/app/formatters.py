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

if TYPE_CHECKING:
    from jbt.app.build import BuildResult
    from jbt.app.extract import UnboundSection, UnsupportedItem
    from jbt.checks.coverage import CoverageOutcome, LifecycleViolation
    from jbt.model.events import Event


def _recon_badge(recon: ReconciliationResult | None, *, styled: bool = False) -> str:
    if recon is None or recon.status == ReconciliationStatus.UNVERIFIED:
        text = "[UNVERIFIED: no balance assertion]"
        return click.style(text, fg="yellow") if styled else text
    if recon.status == ReconciliationStatus.OK:
        text = f"[PASS as of {recon.as_of}]"
        return click.style(text, fg="green") if styled else text
    exp = format_decimal(recon.expected) if recon.expected else "?"
    diff = format_decimal(recon.difference) if recon.difference else "?"
    text = f"[FAIL expected {exp}, diff {diff}]"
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
    lines = [
        f"jbt build ({result.config.entity.value}) through {result.as_of.isoformat()}",
        "",
        "Accounts:",
    ]
    recon_by_key = {(r.account, r.commodity): r for r in result.reconciliations}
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
        f"Blocked: {len(result.blocked)}  |  "
        f"Stale fixes: {len(result.stale_corrections)}  |  "
        f"Stale transfers: {len(result.stale_transfers)}"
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
                    f"date {result.as_of.isoformat()}. Pass --as-of YYYY-MM-DD to "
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
                [f"  {det.identity.value}" for det in result.blocked],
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
    lines = [
        f"Transaction: {event.identity.value}",
        f"Date:        {event.when.isoformat()} ({event.effective_role.value})",
        f"Kind/State:  {event.kind.value} / {event.state.value}",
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
    weights = {w.posting.value: w for w in result.book.weights}
    for leg in event.legs:
        pid = event.leg_id(leg).value
        target = (
            f"account:{leg.account.value}"
            if leg.account is not None
            else f"category:{leg.category.value}"
            if leg.category is not None
            else "category:(unclassified)"
        )
        w = weights.get(pid)
        w_str = (
            f"  [weight {format_decimal(w.amount)} {w.commodity.value}]" if w else ""
        )
        lines.append(
            f"  {leg.key.value:<14} {leg.role.value:<12} {target:<28} "
            f"{format_decimal(leg.amount):>10} {leg.commodity.value}{w_str}"
        )

    matched_rules = [
        ev
        for ev in result.book.resolution.rules
        if ev.event == event.identity and ev.matched
    ]
    if matched_rules:
        lines.extend(["", "Matched rules:"])
        lines.extend(f"  {ev.rule.key.value}" for ev in matched_rules)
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


def build_json(result: BuildResult) -> dict[str, object]:
    """Serialize BuildResult into a machine-readable JSON object."""
    return {
        "entity": result.config.entity.value,
        "as_of": result.as_of.isoformat(),
        "ok": result.ok,
        "accounts": {
            f"{acc}:{comm}": format_decimal(amt)
            for (acc, comm), amt in result.account_totals.items()
        },
        "reconciliations": [
            {
                "account": r.account,
                "commodity": r.commodity,
                "as_of": r.as_of.isoformat() if r.as_of else None,
                "status": r.status.value,
                "expected": format_decimal(r.expected) if r.expected else None,
                "observed": format_decimal(r.observed) if r.observed else None,
                "difference": format_decimal(r.difference) if r.difference else None,
            }
            for r in result.reconciliations
        ],
        "uncategorized_count": len(result.uncategorized),
        "blocked_count": len(result.blocked),
        "stale_corrections": [
            {"id": s.correction_id, "txn_id": s.txn_id, "reason": s.reason}
            for s in result.stale_corrections
        ],
        "stale_transfers": [
            {"id": s.transfer_id, "reason": s.reason} for s in result.stale_transfers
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
        "blocked": [d.identity.value for d in result.blocked],
        "stale_corrections": [s.correction_id for s in result.stale_corrections],
        "stale_transfers": [s.transfer_id for s in result.stale_transfers],
        "unsupported": _serialize_unsupported(result.unsupported),
        "unbound_sections": _serialize_unbound(result.unbound_sections),
        "coverage_failures": [
            _serialize_coverage(c, include_status=False)
            for c in result.coverage
            if c.status == CheckStatus.FAIL
        ],
        "lifecycle_violations": _serialize_lifecycle(result.lifecycle_violations),
        "blocking_findings": list(_blocking_findings(result)),
    }
