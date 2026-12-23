"""Local financial commands in the externally installed application."""

import argparse
import json
import sys
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from jbt.domain.decisions import IdentityMode
from jbt.domain.quantity import FactKind
from jbt.runtime.network import NetworkAccessError, processing

if TYPE_CHECKING:
    from collections.abc import Callable
    from types import ModuleType

    from jbt.runtime.review.requests import DecisionRequest

# Runtime modules load inside handlers, after network denial is in force.
type _Handler = Callable[[Path, argparse.Namespace], object]


def _iso_day(value: str) -> date:
    try:
        day = date.fromisoformat(value)
    except ValueError:
        day = None
    # Half-open reporting periods need a following day.
    if day is None or day.isoformat() != value or day == date.max:
        message = "expected YYYY-MM-DD before 9999-12-31"
        raise argparse.ArgumentTypeError(message)
    return day


def _command(
    commands: argparse._SubParsersAction,
    name: str,
    run: _Handler,
    help_text: str | None = None,
) -> argparse.ArgumentParser:
    command = (
        commands.add_parser(name)
        if help_text is None
        else commands.add_parser(name, help=help_text)
    )
    command.add_argument("--root", type=Path, required=True)
    command.set_defaults(run=run)
    return command


def _init(root: Path, _arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415

    return {"entity": record.init(root)}


def _add_account(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415

    return {
        "id": record.add_account(
            root, arguments.name, kind=arguments.kind, code=arguments.currency
        )
    }


def _add_instrument(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415

    return {"id": record.add_instrument(root, arguments.name)}


def _rename(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415

    record.rename(
        root,
        arguments.previous,
        arguments.name,
        instrument=arguments.command == "instrument",
    )
    return {"name": arguments.name}


def _bind_instrument(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415

    record.bind_instrument(
        root, arguments.name, scope=arguments.source_scope, token=arguments.token
    )
    return {"name": arguments.name, "token": arguments.token}


def _intake(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415
    from jbt.runtime.execution import observe_execution  # noqa: PLC0415

    execution = observe_execution()
    return asdict(
        record.intake(
            root,
            arguments.source,
            request=record.Intake(
                arguments.reference,
                arguments.acquired_at,
                arguments.source_scope,
                arguments.importer,
            ),
            execution=execution,
            accept_known=arguments.accept_known,
        )
    )


def _inspect(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415
    from jbt.runtime.execution import observe_execution  # noqa: PLC0415

    return asdict(
        record.inspect(root, arguments.reference, execution=observe_execution())
    )


def _section_choices(arguments: argparse.Namespace) -> dict[int, str | None]:
    from jbt.contracts.primitives import ContractError, require  # noqa: PLC0415

    try:
        included = [(int(section), name) for section, name in arguments.bind]
    except ValueError:
        code = "intake_section_number"
        raise ContractError(code, "accept") from None
    choices: dict[int, str | None] = dict(included)
    choices.update(dict.fromkeys(arguments.exclude))
    require(
        len(choices) == len(included) + len(arguments.exclude),
        "intake_section_duplicate",
        "accept",
    )
    return choices


def _accept(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime import record  # noqa: PLC0415
    from jbt.runtime.execution import observe_execution  # noqa: PLC0415

    execution = observe_execution()
    record.accept(
        root,
        arguments.reference,
        fingerprint=arguments.fingerprint,
        choices=_section_choices(arguments),
        execution=execution,
    )
    return {"reference": arguments.reference}


def _build(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime.authoring import resolve_record  # noqa: PLC0415
    from jbt.runtime.execution import observe_execution  # noqa: PLC0415
    from jbt.runtime.publish import publish_build  # noqa: PLC0415

    return publish_build(
        root,
        resolve=lambda select: resolve_record(
            root, as_of=arguments.as_of, select=select
        ),
        execution=observe_execution(),
        comparison_baseline=arguments.comparison_baseline,
    )


def _verify(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime.execution import observe_execution  # noqa: PLC0415
    from jbt.runtime.replay import verify  # noqa: PLC0415

    return verify(
        root, baseline_digest=arguments.baseline, execution=observe_execution()
    )


def _show(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime.review import view  # noqa: PLC0415

    return view.show(root, attempt=arguments.attempt, identifier=arguments.identifier)


def _correct(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.contracts.primitives import require  # noqa: PLC0415
    from jbt.runtime.review import commands  # noqa: PLC0415

    field = value = None
    if arguments.assignment is not None:
        field, separator, value = arguments.assignment.partition("=")
        require(bool(separator), "assignment_syntax", "correct")
    elif arguments.clear is not None:
        field = arguments.clear
    return commands.correct(
        root,
        attempt=arguments.attempt,
        identifier=arguments.target,
        decision_key=arguments.key,
        reason=arguments.reason,
        field=field,
        value=value,
        children=tuple(arguments.split),
        supersede=arguments.supersede,
    )


def _decide(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime.review import commands, requests  # noqa: PLC0415

    return commands.decide(
        root,
        attempt=arguments.attempt,
        decision_key=arguments.key,
        reason=arguments.reason,
        request=arguments.request(requests, arguments),
        supersede=arguments.supersede,
    )


def _retract(root: Path, arguments: argparse.Namespace) -> object:
    from jbt.runtime.review import commands  # noqa: PLC0415

    return commands.retract(
        root,
        attempt=arguments.attempt,
        decision_key=arguments.entry,
        reason=arguments.reason,
    )


def _revision_request(
    requests: ModuleType, arguments: argparse.Namespace
) -> DecisionRequest:
    try:
        start, end = (
            date.fromisoformat(arguments.start),
            date.fromisoformat(arguments.end),
        )
    except ValueError as error:
        from jbt.contracts.primitives import ContractError  # noqa: PLC0415

        code = "decision_period_invalid"
        raise ContractError(code, "decide") from error
    return requests.RevisionRequest(
        tuple(arguments.replace),
        tuple(arguments.replacement),
        arguments.account,
        FactKind(arguments.fact_kind),
        arguments.basis,
        start,
        end,
    )


def _record_commands(commands: argparse._SubParsersAction) -> None:
    from jbt.runtime.record import AccountKind  # noqa: PLC0415

    _command(commands, "init", _init, "Start a private record")
    for kind, add_named in (
        ("account", _add_account),
        ("instrument", _add_instrument),
    ):
        command = commands.add_parser(kind, help=f"Manage named {kind} identities")
        command.add_argument("--root", type=Path, required=True)
        operations = command.add_subparsers(dest="operation", required=True)
        add = operations.add_parser("add")
        add.add_argument("name")
        add.set_defaults(run=add_named)
        rename = operations.add_parser("rename")
        rename.add_argument("previous")
        rename.add_argument("name")
        rename.set_defaults(run=_rename)
        if kind == "account":
            add.add_argument(
                "--kind", type=AccountKind, choices=list(AccountKind), required=True
            )
            add.add_argument("--currency", required=True)
        else:
            bind = operations.add_parser("bind")
            bind.add_argument("name")
            bind.add_argument("--source-scope", required=True)
            bind.add_argument("--token", required=True)
            bind.set_defaults(run=_bind_instrument)


def _intake_commands(commands: argparse._SubParsersAction) -> None:
    intake = _command(
        commands, "intake", _intake, "Retain evidence and preview its sections"
    )
    intake.add_argument("source", type=Path)
    intake.add_argument("--reference", required=True)
    intake.add_argument("--acquired-at", required=True)
    intake.add_argument("--source-scope")
    profile = intake.add_mutually_exclusive_group(required=True)
    profile.add_argument(
        "--importer",
        help="Installed importer, e.g. ofx, fidelity-history, or ibkr-flex",
    )
    profile.add_argument("--archive-only", action="store_true")
    intake.add_argument(
        "--accept-known",
        action="store_true",
        help="Accept only if every section has a confirmed binding",
    )
    inspect = _command(commands, "inspect", _inspect, "Preview a retained receipt")
    inspect.add_argument("reference")
    accept = _command(
        commands, "accept", _accept, "Confirm a preview's section bindings"
    )
    accept.add_argument("reference")
    accept.add_argument("--fingerprint", required=True)
    accept.add_argument(
        "--bind",
        nargs=2,
        metavar=("SECTION", "ACCOUNT"),
        action="append",
        default=[],
    )
    accept.add_argument(
        "--exclude", type=int, metavar="SECTION", action="append", default=[]
    )


def _publication_commands(commands: argparse._SubParsersAction) -> None:
    build = _command(commands, "build", _build)
    build.add_argument("--as-of", type=_iso_day, required=True, metavar="YYYY-MM-DD")
    build.add_argument(
        "--comparison-baseline",
        metavar="DESCRIPTOR-DIGEST",
        help="compare position quantities with this generation's summary",
    )
    verify = _command(commands, "verify", _verify)
    verify.add_argument("--baseline", required=True)


def _decision_commands(decide: argparse.ArgumentParser) -> None:
    decisions = decide.add_subparsers(dest="decision", required=True)
    identity = decisions.add_parser("identity")
    identity.add_argument(
        "--mode", choices=[mode.value for mode in IdentityMode], required=True
    )
    identity.add_argument(
        "--canonical", required=True, help="Transaction ID or source record ID"
    )
    identity.add_argument(
        "--member",
        action="append",
        required=True,
        help="Transaction ID or source record ID; repeat per record",
    )
    identity.set_defaults(
        request=lambda requests, a: requests.IdentityRequest(
            IdentityMode(a.mode), a.canonical, tuple(a.member)
        )
    )
    revision = decisions.add_parser("statement-revision")
    revision.add_argument("--replace", action="append", required=True)
    revision.add_argument("--with", dest="replacement", action="append", required=True)
    revision.add_argument("--account", required=True)
    revision.add_argument("--fact-kind", choices=("movement", "balance"), required=True)
    revision.add_argument("--basis", required=True)
    revision.add_argument("--start", required=True)
    revision.add_argument("--end", required=True)
    revision.set_defaults(request=_revision_request)
    transfer = decisions.add_parser("transfer")
    transfer.add_argument("--outgoing", action="append", default=[])
    transfer.add_argument("--incoming", action="append", default=[])
    transfer.add_argument("--commodity", required=True)
    transfer.set_defaults(
        request=lambda requests, a: requests.TransferRequest(
            tuple(a.outgoing), tuple(a.incoming), a.commodity
        )
    )
    document = decisions.add_parser("document")
    document.add_argument("--target", required=True)
    document.add_argument("--document", action="append", required=True)
    document.set_defaults(
        request=lambda requests, a: requests.DocumentLinkRequest(
            a.target, tuple(a.document)
        )
    )
    lifecycle = decisions.add_parser("lifecycle")
    lifecycle.add_argument("--failed-attempt", required=True)
    lifecycle.add_argument("--fee", required=True)
    lifecycle.set_defaults(
        request=lambda requests, a: requests.LifecycleLinkRequest(
            a.failed_attempt, a.fee
        )
    )
    settlement = decisions.add_parser("action-settlement")
    settlement.add_argument("--action", required=True)
    settlement.add_argument("--cash", required=True)
    settlement.set_defaults(
        request=lambda requests, a: requests.ActionSettlementRequest(a.action, a.cash)
    )
    order = decisions.add_parser("order")
    order.add_argument("--before", required=True)
    order.add_argument("--after", required=True)
    order.set_defaults(
        request=lambda requests, a: requests.OrderRequest(a.before, a.after)
    )
    selection = decisions.add_parser("lot-selection")
    selection.add_argument("--target", required=True)
    selection.add_argument(
        "--slice",
        nargs=3,
        metavar=("POSITION", "LOT", "UNITS"),
        action="append",
        required=True,
    )
    selection.set_defaults(
        request=lambda requests, a: requests.LotSelectionRequest(
            a.target,
            tuple((position, lot, units) for position, lot, units in a.slice),
        )
    )


def _review_commands(commands: argparse._SubParsersAction) -> None:
    def command(name: str, run: _Handler) -> argparse.ArgumentParser:
        parsed = _command(commands, name, run)
        parsed.add_argument("--attempt", required=True)
        return parsed

    command("show", _show).add_argument("identifier")
    command("review", _show).set_defaults(identifier=None)
    correct = command("correct", _correct)
    correct.add_argument("--target", required=True)
    correct.add_argument("--key", required=True)
    operation = correct.add_mutually_exclusive_group(required=True)
    operation.add_argument("--set", dest="assignment")
    operation.add_argument("--clear")
    operation.add_argument("--split", action="append", default=[])
    correct.add_argument("--supersede")
    correct.add_argument("--reason", required=True)
    decide = command("decide", _decide)
    decide.add_argument("--key", required=True)
    decide.add_argument("--reason", required=True)
    decide.add_argument("--supersede")
    _decision_commands(decide)
    retract = command("retract", _retract)
    retract.add_argument("entry")
    retract.add_argument("--reason", required=True)


def parser() -> argparse.ArgumentParser:
    """Select local commands without provisioning an execution environment."""
    root = argparse.ArgumentParser(prog="jbt")
    commands = root.add_subparsers(dest="command", required=True)
    _record_commands(commands)
    _intake_commands(commands)
    _publication_commands(commands)
    _review_commands(commands)
    return root


def _run(arguments: argparse.Namespace) -> object:
    from jbt.runtime.project_files import canonical_root  # noqa: PLC0415

    return arguments.run(canonical_root(arguments.root), arguments)


def main() -> int:
    """Emit safe diagnostics and refuse attempted application network access."""
    arguments = parser().parse_args()
    try:
        with processing():
            from jbt.artifacts.beancount.policy import (  # noqa: PLC0415
                BeancountProjectionError,
            )
            from jbt.artifacts.integrity import ArtifactIntegrityError  # noqa: PLC0415
            from jbt.contracts.primitives import ContractError  # noqa: PLC0415
            from jbt.domain.errors import DomainError  # noqa: PLC0415
            from jbt.extraction import ExtractionError  # noqa: PLC0415
            from jbt.storage.errors import StorageError  # noqa: PLC0415

            try:
                result = _run(arguments)
            except (
                ContractError,
                StorageError,
                ArtifactIntegrityError,
                BeancountProjectionError,
                DomainError,
                ExtractionError,
            ) as error:
                sys.stderr.write(f"jbt: {error}\n")
                return 1
        sys.stdout.write(json.dumps(result, sort_keys=True) + "\n")
    except NetworkAccessError as error:
        sys.stderr.write(f"jbt: {error}\n")
        return 1
    except OSError as error:
        sys.stderr.write(f"jbt: filesystem operation failed (errno {error.errno})\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
