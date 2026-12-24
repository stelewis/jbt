"""Thin Click command-line interface for jbt."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import click

from jbt.app.build import run_build
from jbt.app.config import ConfigError, parse_decimal
from jbt.app.corrections import CorrectionError, SplitItem
from jbt.app.formatters import (
    build_json,
    format_build_summary,
    format_review,
    format_show,
    review_json,
)
from jbt.app.manual import ManualSplit, ManualTransaction
from jbt.app.transfers import TransferError
from jbt.app.vault import VaultError, project_lock
from jbt.app.workflows import (
    add_manual_transaction,
    fix_transaction,
    import_file,
    init_project,
    link_transfer,
    publish_build,
)
from jbt.sinks.beancount import BeancountRenderError
from jbt.sinks.parquet import ParquetRenderError

if TYPE_CHECKING:
    from collections.abc import Sequence

_CLI_ERRORS = (
    BeancountRenderError,
    ConfigError,
    CorrectionError,
    ParquetRenderError,
    TransferError,
    VaultError,
    ValueError,
)


class _IsoDateParam(click.ParamType):
    name = "YYYY-MM-DD"

    def convert(
        self,
        value: object,
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> date | None:
        if value is None or type(value) is date:
            return value
        if isinstance(value, str):
            try:
                return date.fromisoformat(value)
            except ValueError:
                pass
        return self.fail(f"invalid date {value!r}; expected YYYY-MM-DD", param, ctx)


ISO_DATE = _IsoDateParam()


def _parse_bind_args(raw: Sequence[str]) -> dict[str, str | None]:
    bindings: dict[str, str | None] = {}
    for item in raw:
        if "=" not in item:
            message = f"expected SECTION=ACCOUNT (or SECTION=ignore), got {item!r}"
            raise ValueError(message)
        sec, target = item.split("=", 1)
        sec = sec.strip()
        target = target.strip()
        bindings[sec] = None if target.lower() in {"ignore", "none", "-"} else target
    return bindings


def _parse_split_args(raw: Sequence[str]) -> tuple[SplitItem, ...]:
    items: list[SplitItem] = []
    for entry in raw:
        if "=" not in entry:
            message = f"expected CATEGORY=AMOUNT, got {entry!r}"
            raise ValueError(message)
        cat, amt = entry.split("=", 1)
        cat = cat.strip()
        amt = amt.strip()
        if not cat or not amt:
            message = f"expected CATEGORY=AMOUNT, got {entry!r}"
            raise ValueError(message)
        items.append(
            SplitItem(category=cat, amount=parse_decimal(amt, location=f"split.{cat}"))
        )
    return tuple(items)


def _interactive_prompter(
    index: int,
    sec_id: str,
    provider_id: str,
    account_keys: tuple[str, ...],
) -> str | None:
    choices = [*account_keys, "ignore"]
    choice = click.prompt(
        f"Bind section {index} ({sec_id}, account={provider_id})",
        type=click.Choice(choices, case_sensitive=False),
    )
    return None if choice == "ignore" else choice


def _fail(exc: Exception) -> None:
    click.secho(f"error: {exc}", fg="red", err=True)
    raise SystemExit(2)


@click.group(
    help="Reproducible financial records from archived source documents.",
)
def cli() -> None:
    """Root command group for jbt."""


@cli.command("init")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option(
    "--entity",
    default="personal",
    help="Natural or legal person identifier for this record.",
)
def cmd_init(root: Path, entity: str) -> None:
    """Initialize a new jbt workspace."""
    try:
        init_project(root, entity=entity)
    except _CLI_ERRORS as exc:
        _fail(exc)
    click.echo(f"Initialized jbt workspace in {root}")


@cli.command("import")
@click.argument("files", nargs=-1, required=True, type=click.Path(path_type=Path))
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--importer", default=None, help="Override auto-detected importer.")
@click.option("--scope", default=None, help="Source namespace for bindings and IDs.")
@click.option("--reference", default=None, help="Reference name (single file only).")
@click.option(
    "--bind",
    "bind_args",
    multiple=True,
    help="Bind SECTION=ACCOUNT (or SECTION=ignore).",
)
@click.option(
    "--prompt/--no-prompt",
    default=True,
    help="Prompt interactively for unbound sections.",
)
def cmd_import(
    files: tuple[Path, ...],
    root: Path,
    importer: str | None,
    scope: str | None,
    reference: str | None,
    bind_args: tuple[str, ...],
    *,
    prompt: bool,
) -> None:
    """Archive and import source files."""
    try:
        explicit = _parse_bind_args(bind_args)
        prompter = _interactive_prompter if prompt else None
        for path in files:
            ref = reference if len(files) == 1 else None
            entry, notes = import_file(
                root,
                path,
                importer=importer,
                scope=scope,
                reference=ref,
                bindings=explicit,
                prompter=prompter,
            )
            click.echo(
                f"Imported {path.name} as {entry.reference!r} "
                f"({entry.importer}, sha256={entry.sha256[:12]})"
            )
            for line in notes:
                click.echo(line)
    except _CLI_ERRORS as exc:
        _fail(exc)


@cli.command("build")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help="Reporting date.")
@click.option(
    "--beancount",
    is_flag=True,
    help="Require ledger.beancount generation (fails if unrepresentable).",
)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def cmd_build(
    root: Path,
    as_of: date | None,
    *,
    beancount: bool,
    as_json: bool,
) -> None:
    """Rebuild financial records, reconcile balances, and publish outputs."""
    try:
        with project_lock(root):
            result = run_build(root, as_of=as_of)
            if result.ok:
                publish_build(root, result, beancount=True if beancount else None)
    except _CLI_ERRORS as exc:
        _fail(exc)
    if not result.ok and beancount:
        _fail(BeancountRenderError("cannot render Beancount for a build with errors"))
    if as_json:
        click.echo(json.dumps(build_json(result), indent=2))
    else:
        click.echo(format_build_summary(result, styled=sys.stdout.isatty()))
    if not result.ok:
        raise SystemExit(1)


@cli.command("review")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help="Reporting date.")
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def cmd_review(root: Path, as_of: date | None, *, as_json: bool) -> None:
    """List uncategorized, blocked, and stale items."""
    try:
        result = run_build(root, as_of=as_of)
    except _CLI_ERRORS as exc:
        _fail(exc)
    if as_json:
        click.echo(json.dumps(review_json(result), indent=2))
    else:
        click.echo(format_review(result))


@cli.command("fix")
@click.argument("txn_id")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--category", default=None, help="Assign category key.")
@click.option("--payee", default=None, help="Override payee.")
@click.option("--narration", default=None, help="Override narration.")
@click.option(
    "--split",
    "split_args",
    multiple=True,
    help="Split boundary leg as CATEGORY=AMOUNT (repeatable, must conserve total).",
)
@click.option("--reason", default="manual correction", help="Reason for edit.")
@click.option("--as-of", type=ISO_DATE, default=None, help="Reporting date.")
def cmd_fix(
    txn_id: str,
    root: Path,
    category: str | None,
    payee: str | None,
    narration: str | None,
    split_args: tuple[str, ...],
    reason: str,
    as_of: date | None,
) -> None:
    """Record a guarded correction or conserving split on a transaction."""
    try:
        splits = _parse_split_args(split_args) if split_args else ()
        correction = fix_transaction(
            root,
            txn_id,
            category=category,
            payee=payee,
            narration=narration,
            splits=splits,
            reason=reason,
            as_of=as_of,
        )
    except _CLI_ERRORS as exc:
        _fail(exc)
    click.echo(f"Recorded {correction.id} for {correction.txn_id}")


@cli.command("link")
@click.argument("outgoing_id")
@click.argument("incoming_id")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--reason", default="internal transfer", help="Reason for link.")
@click.option("--as-of", type=ISO_DATE, default=None, help="Reporting date.")
def cmd_link(
    outgoing_id: str,
    incoming_id: str,
    root: Path,
    reason: str,
    as_of: date | None,
) -> None:
    """Link an outgoing and incoming transaction as an internal transfer."""
    try:
        link = link_transfer(root, outgoing_id, incoming_id, reason=reason, as_of=as_of)
    except _CLI_ERRORS as exc:
        _fail(exc)
    click.echo(
        f"Linked {link.id}: {link.outgoing_txn_id[:12]} -> {link.incoming_txn_id[:12]}"
    )


@cli.command("add")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--date", "when", type=ISO_DATE, required=True, help="Transaction date.")
@click.option("--account", required=True, help="Account key from jbt.toml.")
@click.option("--amount", required=True, help="Signed decimal amount (e.g. -12.50).")
@click.option("--currency", default=None, help="Override account currency.")
@click.option("--category", default=None, help="Category key from jbt.toml.")
@click.option("--payee", default=None, help="Payee name.")
@click.option("--narration", default=None, help="Description or memo.")
@click.option(
    "--split",
    "split_args",
    multiple=True,
    help="Split category allocation as CATEGORY=AMOUNT.",
)
@click.option("--id", "txn_id", default=None, help="Explicit manual transaction ID.")
def cmd_add(  # noqa: PLR0913, PLR0917
    root: Path,
    when: date,
    account: str,
    amount: str,
    currency: str | None,
    category: str | None,
    payee: str | None,
    narration: str | None,
    split_args: tuple[str, ...],
    txn_id: str | None,
) -> None:
    """Add a manual transaction to manual.toml."""
    try:
        parsed_splits = tuple(
            ManualSplit(category=sp.category, amount=sp.amount)
            for sp in _parse_split_args(split_args)
        )
        item = add_manual_transaction(
            root,
            ManualTransaction(
                id=txn_id or "",
                when=when,
                account=account,
                amount=parse_decimal(amount, location="amount"),
                currency=currency,
                category=category,
                payee=payee,
                narration=narration,
                splits=parsed_splits,
            ),
        )
    except _CLI_ERRORS as exc:
        _fail(exc)
    click.echo(f"Added manual transaction {item.id} to manual.toml")


@cli.command("show")
@click.argument("txn_id")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    help="Workspace directory.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help="Reporting date.")
def cmd_show(txn_id: str, root: Path, as_of: date | None) -> None:
    """Inspect a transaction's source facts, rules, corrections, and lot slices."""
    try:
        result = run_build(root, as_of=as_of)
        output = format_show(result, txn_id)
    except _CLI_ERRORS as exc:
        _fail(exc)
    click.echo(output)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI entrypoint."""
    try:
        cli.main(args=list(argv) if argv is not None else None, standalone_mode=False)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 1
    except click.ClickException as exc:
        exc.show()
        return exc.exit_code
    return 0
