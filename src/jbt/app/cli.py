"""Thin Click command-line interface for jbt."""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import click

if TYPE_CHECKING:
    from collections.abc import Sequence

    from jbt.app.corrections import SplitItem
    from jbt.app.documents import DocumentKind, DocumentPeriod
    from jbt.app.workflows import BindAction, ImportItem

_CONTEXT_SETTINGS = {"help_option_names": ["-h", "--help"]}
_AS_OF_HELP = "Reporting date (defaults to the latest dated evidence, not today)."


def _cli_errors() -> tuple[type[Exception], ...]:
    from jbt.app.config import ConfigError  # noqa: PLC0415
    from jbt.app.corrections import CorrectionError  # noqa: PLC0415
    from jbt.app.documents import DocumentError  # noqa: PLC0415
    from jbt.app.transfers import TransferError  # noqa: PLC0415
    from jbt.app.vault import VaultError  # noqa: PLC0415

    return (
        ConfigError,
        CorrectionError,
        DocumentError,
        TransferError,
        VaultError,
        ValueError,
    )


def _build_errors() -> tuple[type[Exception], ...]:
    from jbt.sinks.beancount import BeancountRenderError  # noqa: PLC0415
    from jbt.sinks.parquet import ParquetRenderError  # noqa: PLC0415

    return (*_cli_errors(), BeancountRenderError, ParquetRenderError)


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
    from jbt.app.config import parse_decimal  # noqa: PLC0415
    from jbt.app.corrections import SplitItem  # noqa: PLC0415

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
    _sec_id: str,
    hint: str,
    account_keys: tuple[str, ...],
) -> str | BindAction:
    from jbt.app.workflows import BindAction  # noqa: PLC0415

    choices = [*account_keys, BindAction.IGNORE.value, BindAction.SKIP.value]
    choice = click.prompt(
        f"Bind section {index} ({hint})",
        type=click.Choice(choices, case_sensitive=False),
    )
    if choice == BindAction.SKIP.value:
        return BindAction.SKIP
    if choice == BindAction.IGNORE.value:
        return BindAction.IGNORE
    return choice


def _fail(exc: Exception) -> None:
    click.secho(f"error: {exc}", fg="red", err=True)
    raise SystemExit(2)


@click.group(
    context_settings=_CONTEXT_SETTINGS,
    help="Reproducible financial records from archived source documents.",
)
def cli() -> None:
    """Root command group for jbt."""


@cli.command("init")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
    help="Workspace directory.",
)
@click.option(
    "--entity",
    default="personal",
    show_default=True,
    help="Natural or legal person identifier for this record.",
)
@click.option(
    "--vault",
    type=click.Path(),
    default=None,
    help="Vault directory for archived source blobs.  [default: <root>/vault]",
)
@click.option(
    "--inbox",
    type=click.Path(),
    default=None,
    help="Inbox directory scanned by default during `jbt import`.",
)
def cmd_init(root: Path, entity: str, vault: str | None, inbox: str | None) -> None:
    """Initialize a new jbt workspace."""
    from jbt.app.workflows import init_project  # noqa: PLC0415

    try:
        init_project(root, entity=entity, vault=vault, inbox=inbox)
    except _cli_errors() as exc:
        _fail(exc)
    click.echo(f"Initialized jbt workspace in {root}")


def _echo_import_item(item: ImportItem, *, dry_run: bool) -> None:
    from jbt.app.workflows import (  # noqa: PLC0415
        ArchivedItem,
        ArchiveStatus,
        ImportErrorItem,
        SkippedItem,
    )

    match item:
        case ArchivedItem(
            path=path, status=status, entry=entry, notes=notes, cleaned=cleaned
        ):
            clean_tag = (
                " [would clean]"
                if cleaned and dry_run
                else " [cleaned]"
                if cleaned
                else ""
            )
            if status == ArchiveStatus.IMPORTED:
                verb = "Would import" if dry_run else "Imported"
                click.echo(
                    f"{verb} {path.name} as {entry.reference!r} "
                    f"({entry.importer}, sha256={entry.sha256[:12]}){clean_tag}"
                )
                for line in notes:
                    click.echo(line)
            elif status == ArchiveStatus.REBOUND:
                verb = (
                    "Would update bindings for" if dry_run else "Updated bindings for"
                )
                click.echo(f"{verb} {path.name} as {entry.reference!r}{clean_tag}")
                for line in notes:
                    click.echo(line)
            else:
                click.echo(
                    f"Already archived: {path.name} ({entry.reference!r}){clean_tag}"
                )
        case SkippedItem(path=path, reason=reason, notes=notes):
            click.echo(f"Skipped {path.name} ({reason})")
            for line in notes:
                click.echo(line)
        case ImportErrorItem(path=path, reason=reason):
            click.secho(f"Error {path.name}: {reason}", fg="red", err=True)


def _echo_import_summary(
    items: Sequence[ImportItem], *, dry_run: bool, clean: bool
) -> None:
    from jbt.app.workflows import (  # noqa: PLC0415
        ArchivedItem,
        ArchiveStatus,
        ImportErrorItem,
        SkippedItem,
    )

    imported = rebound = archived = skipped = errors = cleaned_count = 0
    for item in items:
        match item:
            case ArchivedItem(status=status, cleaned=cleaned):
                cleaned_count += int(cleaned)
                if status == ArchiveStatus.IMPORTED:
                    imported += 1
                elif status == ArchiveStatus.REBOUND:
                    rebound += 1
                else:
                    archived += 1
            case SkippedItem():
                skipped += 1
            case ImportErrorItem():
                errors += 1

    summary_parts = [
        f"{imported} imported",
        f"{rebound} rebound" if rebound else None,
        f"{archived} already archived",
        f"{skipped} skipped" if skipped else None,
        f"{errors} error(s)" if errors else None,
        f"{cleaned_count} {'would be cleaned' if dry_run else 'cleaned'}"
        if clean
        else None,
    ]
    click.echo(
        "Summary: " + ", ".join(part for part in summary_parts if part is not None)
    )


@cli.command("import")
@click.argument("paths", nargs=-1, required=False, type=click.Path(path_type=Path))
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
    help="Workspace directory.",
)
@click.option("--importer", default=None, help="Override auto-detected importer.")
@click.option(
    "--bind",
    "bind_args",
    multiple=True,
    help="Bind SECTION=ACCOUNT or SECTION=ignore (repeatable).",
)
@click.option(
    "--prompt/--no-prompt",
    default=True,
    show_default=True,
    help="Prompt interactively for unbound sections.",
)
@click.option(
    "--recursive",
    is_flag=True,
    help="Scan subdirectories when importing a directory or inbox.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Preview what would be imported or cleaned without modifying anything.",
)
@click.option(
    "--clean",
    is_flag=True,
    help="Remove originals after verifying archive custody in vault/ and sources.json.",
)
def cmd_import(
    paths: tuple[Path, ...],
    root: Path,
    importer: str | None,
    bind_args: tuple[str, ...],
    *,
    prompt: bool,
    recursive: bool,
    dry_run: bool,
    clean: bool,
) -> None:
    """Archive and import source files, directories, or the configured inbox."""
    from jbt.app.workflows import import_paths  # noqa: PLC0415

    try:
        explicit = _parse_bind_args(bind_args)
        prompter = _interactive_prompter if prompt else None
        batch = import_paths(
            root,
            paths,
            importer=importer,
            bindings=explicit,
            prompter=prompter,
            recursive=recursive,
            dry_run=dry_run,
            clean=clean,
        )
    except _cli_errors() as exc:
        _fail(exc)

    if dry_run:
        click.echo("Dry run — no files written or removed.")
    if not batch.items:
        target = batch.source_label or "specified path(s)"
        click.echo(f"No files found in {target}.")
        return

    for item in batch.items:
        _echo_import_item(item, dry_run=dry_run)

    if len(batch.items) > 1 or batch.source_label is not None or dry_run:
        _echo_import_summary(batch.items, dry_run=dry_run, clean=clean)
    if batch.has_errors:
        raise SystemExit(2)


@cli.command(
    "build",
    short_help="Rebuild records, reconcile balances, and publish outputs.",
)
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
    help="Workspace directory.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help=_AS_OF_HELP)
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
    from jbt.app.build import run_build  # noqa: PLC0415
    from jbt.app.formatters import build_json, format_build_summary  # noqa: PLC0415
    from jbt.app.vault import project_lock  # noqa: PLC0415
    from jbt.app.workflows import publish_build  # noqa: PLC0415
    from jbt.sinks.beancount import BeancountRenderError  # noqa: PLC0415

    try:
        with project_lock(root):
            result = run_build(root, as_of=as_of)
            if result.ok:
                publish_build(root, result, beancount=True if beancount else None)
    except _build_errors() as exc:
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
    show_default=True,
    help="Workspace directory.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help=_AS_OF_HELP)
@click.option("--json", "as_json", is_flag=True, help="Emit JSON output.")
def cmd_review(
    root: Path,
    as_of: date | None,
    *,
    as_json: bool,
) -> None:
    """List uncategorized, blocked, and stale items."""
    from jbt.app.build import run_build  # noqa: PLC0415
    from jbt.app.formatters import format_review, review_json  # noqa: PLC0415

    try:
        result = run_build(root, as_of=as_of)
    except _cli_errors() as exc:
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
    show_default=True,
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
@click.option(
    "--reason",
    default="manual correction",
    show_default=True,
    help="Reason for edit.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help=_AS_OF_HELP)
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
    from jbt.app.workflows import fix_transaction  # noqa: PLC0415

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
    except _cli_errors() as exc:
        _fail(exc)
    click.echo(f"Recorded {correction.id} for {correction.txn_id}")


@cli.command("link")
@click.argument("outgoing_id")
@click.argument("incoming_id")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
    help="Workspace directory.",
)
@click.option(
    "--reason",
    default="internal transfer",
    show_default=True,
    help="Reason for link.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help=_AS_OF_HELP)
def cmd_link(
    outgoing_id: str,
    incoming_id: str,
    root: Path,
    reason: str,
    as_of: date | None,
) -> None:
    """Link an outgoing and incoming transaction as an internal transfer."""
    from jbt.app.workflows import link_transfer  # noqa: PLC0415

    try:
        link = link_transfer(
            root,
            outgoing_id,
            incoming_id,
            reason=reason,
            as_of=as_of,
        )
    except _cli_errors() as exc:
        _fail(exc)
    click.echo(
        f"Linked {link.id}: {link.outgoing_txn_id[:12]} -> {link.incoming_txn_id[:12]}"
    )


@cli.command("add")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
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
    help="Split category allocation as CATEGORY=AMOUNT (repeatable).",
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
    from jbt.app.config import parse_decimal  # noqa: PLC0415
    from jbt.app.manual import ManualSplit, ManualTransaction  # noqa: PLC0415
    from jbt.app.workflows import add_manual_transaction  # noqa: PLC0415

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
    except _cli_errors() as exc:
        _fail(exc)
    click.echo(f"Added manual transaction {item.id} to manual.toml")


def _parse_period_arg(raw: str | None) -> DocumentPeriod | None:
    if raw is None:
        return None
    from jbt.app.documents import DocumentError, DocumentPeriod  # noqa: PLC0415

    if ".." not in raw:
        message = f"invalid period {raw!r}; expected YYYY-MM-DD..YYYY-MM-DD"
        raise DocumentError(message)
    start_str, end_str = raw.split("..", 1)
    try:
        start = date.fromisoformat(start_str.strip())
        end = date.fromisoformat(end_str.strip())
    except ValueError:
        message = f"invalid period {raw!r}; expected YYYY-MM-DD..YYYY-MM-DD"
        raise DocumentError(message) from None
    return DocumentPeriod(start=start, end=end)


class _DocumentKindParam(click.ParamType):
    name = "KIND"

    def convert(
        self,
        value: object,
        param: click.Parameter | None,
        ctx: click.Context | None,
    ) -> object:
        from jbt.app.documents import DocumentKind  # noqa: PLC0415

        if isinstance(value, DocumentKind):
            return value
        if isinstance(value, str):
            try:
                return DocumentKind(value.lower())
            except ValueError:
                pass
        allowed = ", ".join(k.value for k in DocumentKind)
        return self.fail(
            f"invalid document kind {value!r}; expected one of: {allowed}",
            param,
            ctx,
        )


DOCUMENT_KIND = _DocumentKindParam()


@cli.command("attach")
@click.argument("file_path", type=click.Path(path_type=Path))
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
    help="Workspace directory.",
)
@click.option(
    "--kind",
    type=DOCUMENT_KIND,
    required=True,
    help=(
        "Supporting document kind (statement, receipt, invoice, tax, notice, contract)."
    ),
)
@click.option(
    "--txn",
    "txn_ids",
    multiple=True,
    help="Transaction ID or suffix to substantiate (repeatable).",
)
@click.option(
    "--account",
    "accounts",
    multiple=True,
    help="Account key from jbt.toml to substantiate (repeatable).",
)
@click.option(
    "--entity",
    "attach_entity",
    is_flag=True,
    help="Attach to the workspace entity as a whole.",
)
@click.option(
    "--date",
    "when",
    type=ISO_DATE,
    default=None,
    help="Document date (inferred for single --txn or from --period end).",
)
@click.option(
    "--period",
    "period_raw",
    default=None,
    help="Inclusive period as YYYY-MM-DD..YYYY-MM-DD.",
)
@click.option(
    "--slug",
    default=None,
    help="Lowercase kebab-case label (inferred from payee/narration for single --txn).",
)
@click.option("--as-of", type=ISO_DATE, default=None, help=_AS_OF_HELP)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Preview attachment and cleanup without modifying anything.",
)
@click.option(
    "--clean",
    is_flag=True,
    help="Remove original file after verifying archive custody in vault/.",
)
def cmd_attach(  # noqa: PLR0913, PLR0917
    file_path: Path,
    root: Path,
    kind: DocumentKind,
    txn_ids: tuple[str, ...],
    accounts: tuple[str, ...],
    when: date | None,
    period_raw: str | None,
    slug: str | None,
    as_of: date | None,
    *,
    attach_entity: bool,
    dry_run: bool,
    clean: bool,
) -> None:
    """Archive a supporting document and link it to a financial target."""
    from jbt.app.workflows import AttachRequest, attach_document  # noqa: PLC0415

    try:
        result = attach_document(
            root,
            file_path,
            AttachRequest(
                kind=kind,
                txn_ids=txn_ids,
                accounts=accounts,
                entity=attach_entity,
                when=when,
                period=_parse_period_arg(period_raw),
                slug=slug,
                as_of=as_of,
                dry_run=dry_run,
                clean=clean,
            ),
        )
    except _cli_errors() as exc:
        _fail(exc)

    clean_tag = (
        " [would clean]"
        if result.cleaned and dry_run
        else " [cleaned]"
        if result.cleaned
        else ""
    )
    entry = result.entry
    if result.already_attached:
        click.echo(
            f"Already attached: {file_path.name} as {entry.id} "
            f"(sha256={entry.sha256[:12]}){clean_tag}"
        )
        return
    verb = "Would attach" if dry_run else "Attached"
    slug_part = f"_{entry.slug}" if entry.slug else ""
    click.echo(
        f"{verb} {file_path.name} as {entry.id} "
        f"({entry.when.isoformat()}_{entry.kind.value}{slug_part}, "
        f"sha256={entry.sha256[:12]}){clean_tag}"
    )


@cli.command(
    "show",
    short_help="Inspect a transaction's facts, rules, corrections, and lots.",
)
@click.argument("txn_id")
@click.option(
    "--root",
    type=click.Path(path_type=Path),
    default=Path(),
    show_default=True,
    help="Workspace directory.",
)
@click.option("--as-of", type=ISO_DATE, default=None, help=_AS_OF_HELP)
def cmd_show(
    txn_id: str,
    root: Path,
    as_of: date | None,
) -> None:
    """Inspect a transaction's source facts, rules, corrections, and lot slices."""
    from jbt.app.build import run_build  # noqa: PLC0415
    from jbt.app.formatters import format_show  # noqa: PLC0415

    try:
        result = run_build(root, as_of=as_of)
        output = format_show(result, txn_id)
    except _cli_errors() as exc:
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
