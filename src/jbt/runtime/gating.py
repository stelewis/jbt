"""Turn check results into published findings and authorize outputs by them."""

from collections import defaultdict
from dataclasses import asdict
from typing import TYPE_CHECKING

from jbt.checks.results import CheckKind, CheckStatus
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.values import objects, strings, text
from jbt.domain.numbers import ExactDecimal
from jbt.runtime.declarations import AssertionScopeDeclaration
from jbt.runtime.reconciliation import reconciliation_checks, reconciliation_key
from jbt.runtime.source_checks import retained_source_checks

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

    from jbt.checks.results import Check
    from jbt.domain.ids import SemanticKey
    from jbt.runtime.project import ExtractInput, Project


def check_policy(configuration: Mapping[str, object]) -> frozenset[CheckKind]:
    """Resolve the check kinds requested by the configured sinks."""
    selectors = {
        kind
        for output in objects(configuration["outputs"], "outputs")
        for kind in strings(output["required_checks"], "required_checks")
    }
    require(
        selectors <= {kind.value for kind in CheckKind}, "check_unsupported", "outputs"
    )
    return frozenset(CheckKind(kind) for kind in selectors)


def source_findings(
    project: Project, extracts: tuple[ExtractInput, ...], policy: frozenset[CheckKind]
) -> list[dict[str, object]]:
    """Run source reconciliation and enabled source assertions."""
    checks = reconciliation_checks(project, extracts)
    if CheckKind.SOURCE in policy:
        checks += retained_source_checks(project, extracts)
    return check_findings(project, checks)


def _check_value(
    value: ExactDecimal | int | str | None, commodity: SemanticKey | None
) -> dict[str, object]:
    if isinstance(value, ExactDecimal):
        return {
            "kind": "decimal",
            "value": asdict(value),
            "commodity_id": commodity.value if commodity else None,
        }
    if value is None:
        return {"kind": "unavailable", "reason": "insufficient_evidence"}
    return {"kind": "text" if isinstance(value, str) else "integer", "value": value}


def check_findings(
    project: Project, checks: tuple[Check, ...]
) -> list[dict[str, object]]:
    """Bind independent check results to the project evidence and policies."""
    results: list[dict[str, object]] = []
    for check in checks:
        transfer = check.kind == CheckKind.TRANSFER
        scope: list[dict[str, object]] = []
        if check.account is not None:
            scope.append({"table": "accounts", "key": [check.account.value]})
        elif transfer:
            scope.extend(
                {"table": "postings", "key": [key.value]} for key in check.evidence
            )
        policies = (
            sorted(policy.value for policy in check.policies)
            if check.kind in {CheckKind.COVERAGE, CheckKind.LIFECYCLE}
            else [
                declaration.revision.value
                for declaration in project.of(AssertionScopeDeclaration)
                if check.account is None or declaration.account_id == check.account
            ]
        )
        results.append(
            {
                "check_id": check.key.value,
                "check_kind": check.kind.value,
                "entity_id": project.entity.value,
                "status": check.status.value,
                "severity": "error",
                "expected": _check_value(check.expected, check.commodity),
                "observed": _check_value(check.observed, check.commodity),
                "scope": scope,
                "evidence": []
                if transfer
                else [
                    {"kind": "source_record", "id": key.value} for key in check.evidence
                ],
                "policy_declaration_ids": policies,
                "exception_declaration_id": None,
            }
        )
    return results


def _require_reconciliation(
    project: Project, checks: Sequence[Mapping[str, object]]
) -> None:
    """Every required target needs its own passing finding."""
    indexed = {check["check_id"]: check for check in checks}
    for target in project.reconciliation:
        if not target.required:
            continue
        result = indexed.get(reconciliation_key(target))
        if (
            result is not None
            and result["check_kind"] == f"{target.kind}_reconciliation"
            and result["status"] == CheckStatus.PASS
        ):
            continue
        expected = result.get("expected") if result else None
        detail = (
            f": {expected['value']}"
            if isinstance(expected, dict) and expected.get("kind") == "text"
            else ""
        )
        code = "required_reconciliation_failed"
        raise ContractError(
            code,
            f"{target.id} ({target.kind}, {target.account}/"
            f"{target.position or target.commodity}, {target.basis}, "
            f"{target.start} through {target.end} exclusive){detail}",
        )


def authorize_outputs(
    project: Project,
    configuration: Mapping[str, object],
    checks: Sequence[Mapping[str, object]],
) -> dict[str, object]:
    """Require actual passing findings and bind sink policies to their IDs."""
    _require_reconciliation(project, checks)
    by_kind: dict[object, list[Mapping[str, object]]] = defaultdict(list)
    for check in checks:
        by_kind[check["check_kind"]].append(check)
    for kind, code in (
        (CheckKind.TRANSFER, "transfer_conservation_failed"),
        (CheckKind.LIFECYCLE, "account_lifecycle_failed"),
        (CheckKind.COMMUTATIVITY, "commutativity_failed"),
    ):
        require(
            all(check["status"] == CheckStatus.PASS for check in by_kind.get(kind, ())),
            code,
            "outputs",
        )

    outputs: list[dict[str, object]] = []
    for output in objects(configuration["outputs"], "outputs"):
        sink = text(output["sink"], "sink")
        require(
            sink in {"tabular", "beancount", "summary"}, "sink_unsupported", "outputs"
        )
        selectors = set(strings(output["required_checks"], "required_checks"))
        require(selectors <= by_kind.keys(), "required_check_missing", sink)
        required = [check for selector in selectors for check in by_kind[selector]]
        require(
            all(check["status"] == CheckStatus.PASS for check in required),
            "required_check_failed",
            sink,
        )
        outputs.append(
            {
                "sink": sink,
                "required_checks": sorted(
                    text(check["check_id"], "check") for check in required
                ),
            }
        )
    sinks = {item["sink"] for item in outputs}
    require(
        len(sinks) == len(outputs) and "tabular" in sinks, "output_selection", "outputs"
    )
    return {**configuration, "outputs": outputs}
