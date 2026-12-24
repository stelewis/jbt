"""Human-readable and JSON formatters for jbt CLI outputs."""

from __future__ import annotations

from typing import TYPE_CHECKING

import click

from jbt.app.reconcile import ReconciliationResult, ReconciliationStatus
from jbt.app.workflows import find_event
from jbt.domain.numbers import format_decimal
from jbt.domain.quantity import LegKind
from jbt.model.booking.policy import Pool

if TYPE_CHECKING:
    from jbt.app.build import BuildResult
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


def _blocking_findings(result: BuildResult) -> tuple[str, ...]:
    return tuple(
        f"{f.code.value} ({f.scope.value})"
        for f in result.book.resolution.findings
        if f.blocking
    )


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

    blocking_findings = _blocking_findings(result)
    lines.append("")
    lines.append(
        f"Events: {len(result.book.resolution.events)}  |  "
        f"Uncategorized: {len(result.uncategorized)}  |  "
        f"Blocked: {len(result.blocked)}  |  "
        f"Stale fixes: {len(result.stale_corrections)}  |  "
        f"Stale transfers: {len(result.stale_transfers)}"
    )
    if result.stale_corrections:
        lines.extend(["", "Stale corrections:"])
        lines.extend(
            f"  {stale.correction_id} ({stale.txn_id}): {stale.reason}"
            for stale in result.stale_corrections
        )
    if result.stale_transfers:
        lines.extend(["", "Stale transfers:"])
        lines.extend(
            f"  {stale.transfer_id}: {stale.reason}" for stale in result.stale_transfers
        )
    if result.unsupported:
        lines.extend(["", "Unsupported source items:"])
        lines.extend(
            f"  {item.source_ref} ({item.locator}): {item.family} - {item.reason}"
            for item in result.unsupported
        )
    if blocking_findings:
        lines.extend(["", "Blocking findings:"])
        lines.extend(f"  {finding}" for finding in blocking_findings)
    return "\n".join(lines)


def format_review(result: BuildResult) -> str:
    """Render all items needing review, correction, or resolution."""
    lines: list[str] = []
    if result.stale_corrections:
        lines.append("Stale corrections:")
        lines.extend(
            f"  {stale.correction_id}  {stale.txn_id}  {stale.reason}"
            for stale in result.stale_corrections
        )
    if result.stale_transfers:
        lines.append("Stale transfers:")
        lines.extend(
            f"  {stale.transfer_id}  {stale.reason}" for stale in result.stale_transfers
        )
    if result.unsupported:
        lines.append("Unsupported source items:")
        lines.extend(
            f"  {item.source_ref}  {item.locator}  {item.family}: {item.reason}"
            for item in result.unsupported
        )
    blocking_findings = _blocking_findings(result)
    if blocking_findings:
        lines.append("Blocking findings:")
        lines.extend(f"  {finding}" for finding in blocking_findings)
    if result.blocked:
        lines.append("Blocked events:")
        lines.extend(f"  {det.identity.value}" for det in result.blocked)
    if result.uncategorized:
        lines.append(f"Uncategorized transactions ({len(result.uncategorized)}):")
        for event in result.uncategorized:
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
        "unsupported": [
            {
                "source_ref": u.source_ref,
                "locator": u.locator,
                "family": u.family,
                "reason": u.reason,
            }
            for u in result.unsupported
        ],
        "blocking_findings": list(_blocking_findings(result)),
    }


def review_json(result: BuildResult) -> dict[str, object]:
    """Serialize review items into a machine-readable JSON object."""
    return {
        "uncategorized": [e.identity.value for e in result.uncategorized],
        "blocked": [d.identity.value for d in result.blocked],
        "stale_corrections": [s.correction_id for s in result.stale_corrections],
        "stale_transfers": [s.transfer_id for s in result.stale_transfers],
        "unsupported": [
            {
                "source_ref": u.source_ref,
                "locator": u.locator,
                "family": u.family,
                "reason": u.reason,
            }
            for u in result.unsupported
        ],
        "blocking_findings": list(_blocking_findings(result)),
    }
