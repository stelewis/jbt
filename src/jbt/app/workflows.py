"""Workspace workflow orchestration without CLI transport coupling."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from jbt.app.build import BuildResult, build_project, load_project
from jbt.app.config import (
    CONFIG_FILENAME,
    ConfigError,
    ProjectConfig,
    load_config,
    starter_config,
)
from jbt.app.corrections import (
    CORRECTIONS_FILENAME,
    Correction,
    CorrectionError,
    save_corrections,
    validate_categories,
    validate_splits,
)
from jbt.app.documents import (
    AccountTarget,
    DocumentEntry,
    DocumentError,
    DocumentKind,
    DocumentPeriod,
    DocumentTarget,
    EntityTarget,
    TransactionTarget,
    derive_slug,
    load_documents,
    plan_vault_projection,
    save_documents,
    snapshot_document_expected,
    validate_slug,
)
from jbt.app.guards import snapshot_expected
from jbt.app.manifests import next_id
from jbt.app.manual import (
    ManualTransaction,
    SplitItem,
    append_manual_transaction,
    build_manual_event,
    parse_manual,
    read_manual,
)
from jbt.app.rules import RULES_FILENAME, starter_rules
from jbt.app.transfers import (
    TransferError,
    TransferLink,
    save_transfers,
    validate_transfer_pair,
)
from jbt.app.vault import (
    SOURCES_FILENAME,
    VaultError,
    clean_archived_source,
    now_utc_iso,
    project_lock,
    publish_outputs,
    resolve_inbox_dir,
    resolve_vault_dir,
    sha256_bytes,
    store_bytes,
    write_text_atomic,
)
from jbt.domain.quantity import EventState

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import date
    from pathlib import Path

    from jbt.model.events import Event


_GITIGNORE_FILENAME = ".gitignore"
_STARTER_GITIGNORE = "vault/\nout/\n.jbt.lock\n.out-staging-*\n"


def init_project(
    root: Path,
    *,
    entity: str = "personal",
    vault: str | None = None,
    inbox: str | None = None,
) -> None:
    """Create a starter jbt workspace with config, rules, .gitignore, and vault."""
    starter = starter_config(entity, vault=vault, inbox=inbox)
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / CONFIG_FILENAME
    for filename in (
        CONFIG_FILENAME,
        RULES_FILENAME,
        SOURCES_FILENAME,
        CORRECTIONS_FILENAME,
    ):
        if (root / filename).exists():
            message = f"{root / filename} already exists"
            raise ConfigError(message)
    resolve_vault_dir(root, vault).mkdir(parents=True, exist_ok=True)
    if (inbox_path := resolve_inbox_dir(root, inbox)) is not None:
        inbox_path.mkdir(parents=True, exist_ok=True)
    write_text_atomic(config_path, starter)
    write_text_atomic(root / RULES_FILENAME, starter_rules())
    write_text_atomic(root / SOURCES_FILENAME, "[]\n")
    write_text_atomic(root / CORRECTIONS_FILENAME, "[]\n")
    gitignore_path = root / _GITIGNORE_FILENAME
    if not gitignore_path.exists():
        write_text_atomic(gitignore_path, _STARTER_GITIGNORE)


def find_event(result: BuildResult, txn_id: str) -> Event:
    """Resolve an exact or unambiguous suffix transaction ID in a BuildResult."""
    if not txn_id.strip():
        message = "missing transaction id"
        raise ValueError(message)
    matches = [
        e
        for e in result.book.resolution.events
        if e.identity.value == txn_id or e.identity.value.endswith(txn_id)
    ]
    if not matches:
        message = f"transaction {txn_id!r} not found in current build"
        raise ValueError(message)
    if len(matches) > 1:
        message = f"ambiguous transaction id {txn_id!r}; pass the full id"
        raise ValueError(message)
    return matches[0]


def fix_transaction(
    root: Path,
    txn_id: str,
    *,
    category: str | None = None,
    payee: str | None = None,
    narration: str | None = None,
    splits: tuple[SplitItem, ...] = (),
    reason: str = "manual correction",
    as_of: date | None = None,
) -> Correction:
    """Append a guarded correction targeting a resolved transaction ID."""
    if category is None and payee is None and narration is None and not splits:
        message = "specify at least one of --category, --payee, --narration, or --split"
        raise ValueError(message)
    if category is not None and splits:
        message = "specify either --category or --split, not both"
        raise ValueError(message)
    with project_lock(root):
        project = load_project(root)
        validate_categories(
            category, splits, project.config.category_map(), location="fix"
        )
        result = build_project(project, as_of=as_of)
        target = find_event(result, txn_id)
        if target.state == EventState.RETRACTED:
            message = f"cannot fix retracted transaction {target.identity.value}"
            raise CorrectionError(message)
        if splits:
            validate_splits(target, splits)
        expected = snapshot_expected(target)
        if expected is None:
            message = "cannot fix a transaction without an account position"
            raise CorrectionError(message)
        existing = project.corrections
        correction = Correction(
            id=next_id("corr", (item.id for item in existing)),
            txn_id=target.identity.value,
            reason=reason,
            created_at=now_utc_iso(),
            expected=expected,
            category=category,
            payee=payee,
            narration=narration,
            splits=splits,
        )
        save_corrections(root, (*existing, correction))
        return correction


def link_transfer(
    root: Path,
    outgoing_id: str,
    incoming_id: str,
    *,
    reason: str = "internal transfer",
    as_of: date | None = None,
) -> TransferLink:
    """Link an outgoing and incoming transaction as a conserving internal transfer."""
    with project_lock(root):
        project = load_project(root)
        result = build_project(project, as_of=as_of)
        out_event = find_event(result, outgoing_id)
        in_event = find_event(result, incoming_id)
        validate_transfer_pair(
            out_event, in_event, cost_instruments=project.config.cost_instruments()
        )
        outgoing = snapshot_expected(out_event)
        incoming = snapshot_expected(in_event)
        if outgoing is None or incoming is None:
            message = "cannot link transactions without account positions"
            raise TransferError(message)
        existing = project.transfers
        link = TransferLink(
            id=next_id("xfer", (item.id for item in existing)),
            outgoing_txn_id=out_event.identity.value,
            incoming_txn_id=in_event.identity.value,
            reason=reason,
            created_at=now_utc_iso(),
            expected_outgoing=outgoing,
            expected_incoming=incoming,
        )
        save_transfers(root, (*existing, link))
        return link


def add_manual_transaction(
    root: Path,
    item: ManualTransaction,
) -> ManualTransaction:
    """Validate and atomically append a manual transaction under project lock."""
    with project_lock(root):
        config = load_config(root)
        existing = read_manual(root)
        existing_ids = {entry.id for entry in parse_manual(existing)}
        resolved_id = item.id or next_id("manual", existing_ids)
        if resolved_id in existing_ids:
            message = f"duplicate manual transaction id {resolved_id!r}"
            raise ConfigError(message)
        resolved = replace(item, id=resolved_id)
        build_manual_event(config, resolved)
        append_manual_transaction(root, resolved, existing=existing)
        return resolved


@dataclass(frozen=True, slots=True)
class AttachRequest:
    """Parameters for archiving and linking one supporting document."""

    kind: DocumentKind
    txn_ids: tuple[str, ...] = ()
    accounts: tuple[str, ...] = ()
    entity: bool = False
    when: date | None = None
    period: DocumentPeriod | None = None
    slug: str | None = None
    as_of: date | None = None
    dry_run: bool = False
    clean: bool = False


@dataclass(frozen=True, slots=True)
class AttachResult:
    """Outcome of attaching a supporting document to the vault."""

    entry: DocumentEntry
    already_attached: bool
    cleaned: bool


def _resolve_attach_targets(
    build_res: BuildResult | None,
    config: ProjectConfig,
    *,
    txn_ids: Sequence[str],
    accounts: Sequence[str],
    entity: bool,
) -> tuple[tuple[DocumentTarget, ...], Event | None]:
    known_accounts = config.account_map()
    targets: list[DocumentTarget] = []
    single_event: Event | None = None

    if build_res is not None:
        resolved_events: list[Event] = []
        for raw_id in txn_ids:
            event = find_event(build_res, raw_id)
            targets.append(
                TransactionTarget(
                    txn_id=event.identity.value,
                    expected=snapshot_document_expected(event),
                )
            )
            resolved_events.append(event)
        if len(resolved_events) == 1 and not accounts and not entity:
            single_event = resolved_events[0]

    for acc_key in accounts:
        if acc_key not in known_accounts:
            declared = ", ".join(sorted(known_accounts))
            message = f"unknown account {acc_key!r}; declared accounts: {declared}"
            raise ConfigError(message)
        targets.append(AccountTarget(account=acc_key))

    if entity:
        targets.append(EntityTarget())

    if not targets:
        message = "specify at least one target (--txn, --account, or --entity)"
        raise DocumentError(message)
    if len(set(targets)) != len(targets):
        message = "duplicate attachment target specified"
        raise DocumentError(message)
    return tuple(targets), single_event


def _resolve_attach_slug(
    slug: str | None,
    *,
    single_event: Event | None,
) -> str | None:
    if slug is not None:
        return validate_slug(slug, location="slug")
    if single_event is not None:
        candidate = (
            single_event.payee or single_event.narration or single_event.description
        )
        if candidate:
            return derive_slug(candidate)
    return None


def _attachment_inputs(
    root: Path, request: AttachRequest
) -> tuple[ProjectConfig, tuple[DocumentEntry, ...], BuildResult | None]:
    if not request.txn_ids:
        return load_config(root), load_documents(root), None
    project = load_project(root)
    return (
        project.config,
        project.documents,
        build_project(project, as_of=request.as_of),
    )


def attach_document(
    root: Path,
    source_path: Path,
    request: AttachRequest,
) -> AttachResult:
    """Archive a supporting document in vault/ and record its targets."""
    if not source_path.is_file():
        message = f"document path is not a regular file: {source_path}"
        raise VaultError(message)
    data = source_path.read_bytes()
    digest = sha256_bytes(data)

    def _run() -> AttachResult:
        config, existing, result = _attachment_inputs(root, request)
        targets, single_event = _resolve_attach_targets(
            result,
            config,
            txn_ids=request.txn_ids,
            accounts=request.accounts,
            entity=request.entity,
        )
        resolved_date = request.when
        if resolved_date is None and request.period is not None:
            resolved_date = request.period.end
        if resolved_date is None and single_event is not None:
            resolved_date = single_event.when
        if resolved_date is None:
            message = (
                "specify --date (or --period) when attaching to accounts, "
                "entity, or multiple targets"
            )
            raise DocumentError(message)

        resolved_slug = _resolve_attach_slug(request.slug, single_event=single_event)
        for item in existing:
            if (
                item.sha256 == digest
                and item.kind == request.kind
                and item.when == resolved_date
                and item.period == request.period
                and item.slug == resolved_slug
                and item.targets == targets
            ):
                cleaned = (
                    clean_archived_source(
                        source_path,
                        vault_dir=config.vault_dir,
                        digest=digest,
                        dry_run=request.dry_run,
                        already_in_vault=True,
                    )
                    if request.clean
                    else False
                )
                return AttachResult(
                    entry=item,
                    already_attached=True,
                    cleaned=cleaned,
                )

        entry = DocumentEntry(
            id=next_id("doc", (item.id for item in existing)),
            sha256=digest,
            original_name=source_path.name,
            kind=request.kind,
            when=resolved_date,
            period=request.period,
            slug=resolved_slug,
            attached_at=now_utc_iso(),
            targets=targets,
        )
        if not request.dry_run:
            store_bytes(config.vault_dir, data)
            save_documents(root, (*existing, entry))
        cleaned = (
            clean_archived_source(
                source_path,
                vault_dir=config.vault_dir,
                digest=digest,
                dry_run=request.dry_run,
                already_in_vault=False,
            )
            if request.clean
            else False
        )
        return AttachResult(
            entry=entry,
            already_attached=False,
            cleaned=cleaned,
        )

    if request.dry_run:
        return _run()
    with project_lock(root):
        return _run()


class BuildBlockedError(ValueError):
    """A build with blocking findings cannot replace published outputs."""


def publish_build(
    root: Path,
    result: BuildResult,
    *,
    beancount: bool | None = None,
) -> Path:
    """Write Parquet tables, vault projection, and optional Beancount ledger."""
    if not result.ok:
        message = "cannot publish a build with blocking findings"
        raise BuildBlockedError(message)

    # Defer sink imports so non-publishing commands avoid pyarrow startup cost.
    from jbt.sinks.beancount import (  # noqa: PLC0415
        render_beancount,
        validate_beancount_file,
    )
    from jbt.sinks.parquet import render_parquet_tables  # noqa: PLC0415

    projection = plan_vault_projection(
        root, result.config, result.sources, result.documents
    )
    files = render_parquet_tables(result, projection.document_links)
    has_bc_paths = bool(result.config.accounts) and all(
        acc.beancount is not None for acc in result.config.accounts
    )
    should_render = (
        beancount
        if beancount is not None
        else (has_bc_paths and not result.uncategorized)
    )

    def _validate_ledger(staging: Path) -> None:
        validate_beancount_file(staging / "ledger.beancount")

    if should_render:
        files["ledger.beancount"] = render_beancount(
            result, projection.document_links
        ).encode("utf-8")
    return publish_outputs(
        root,
        files,
        symlinks=projection.symlinks,
        validate_staging=_validate_ledger if should_render else None,
    )
