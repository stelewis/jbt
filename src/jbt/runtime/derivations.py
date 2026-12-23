"""The derivation algorithms a build records, and their retained definitions."""

from typing import TYPE_CHECKING

from jbt.artifacts.integrity import byte_digest
from jbt.contracts.primitives import ContractError
from jbt.domain.canonical import encode_json
from jbt.runtime.declarations import DeclarationKind as Kind

if TYPE_CHECKING:
    from collections.abc import Sequence

    from jbt.runtime.project import Project

_DEFINITIONS = {
    "quantity-v1": {
        "version": 1,
        "position": "Stated signed quantity, with identity retained across zero.",
        "boundary": "Exact opposite boundary quantity; classification is independent.",
        "weights": (
            "Signed units; cash consideration, boundary principal or expense "
            "by role and category."
        ),
        "identity": "Source-key family plus component, or exact retained occurrence.",
    },
    "enrichment-rule-v1": {
        "version": 1,
        "predicate": "Typed pre-enrichment facts; exact equals, in, literal contains.",
        "selection": "Every rule evaluated in order; first scalars win, tags union.",
    },
    "transfer-v1": {
        "version": 1,
        "transit": "Exact opposite source units in the dated transit position.",
        "identity": "Balancing leg identity survives boundary/transit treatment.",
    },
    "quantity-order-v1": {
        "version": 1,
        "precedence": (
            "Comparable effective instants or dates on shared positions; "
            "opening and transfer causality."
        ),
        "ties": (
            "Collective additive claim proof or property reductions-first "
            "nonnegativity; stable IDs serialize, never establish chronology."
        ),
    },
    "individual-cost-v1": {
        "version": 1,
        "lots": "Stable posting origin; broker labels retain source meaning only.",
        "allocation": "Remaining totals prorated under the declared rounding policy.",
        "weights": (
            "Carrying components, consideration, expenses and realized book result."
        ),
    },
    "pooled-cost-v1": {
        "version": 1,
        "allocation": "Atomic entry and proportional releases of remaining totals.",
        "conversion": "Evidenced component totals rounded at pool entry.",
        "transit": "One balance per stable reviewed transfer key.",
    },
    "corporate-action-v1": {
        "version": 1,
        "allocation": "Apply scoped terms and retain exact per-predecessor deltas.",
    },
}
# The declarations each algorithm consumes, and the units it determines.
_SCOPES: dict[str, tuple[tuple[Kind, ...], str]] = {
    "quantity-v1": (
        (
            Kind.ACCOUNT,
            Kind.POSITION,
            Kind.COMMODITY,
            Kind.AUTHORED_FACT,
            Kind.ASSERTION_SCOPE,
        ),
        "quantity",
    ),
    "enrichment-rule-v1": ((Kind.RULE, Kind.CATEGORY), "none"),
    "transfer-v1": ((Kind.ACCOUNT, Kind.POSITION), "quantity"),
    "quantity-order-v1": (
        (Kind.ACCOUNT, Kind.POSITION, Kind.AUTHORED_FACT),
        "quantity",
    ),
    "individual-cost-v1": (
        (
            Kind.POSITION,
            Kind.BOOKING,
            Kind.FEE_ATTRIBUTION,
            Kind.OPENING_LOT,
            Kind.CATEGORY,
        ),
        "units_and_book_commodity",
    ),
    "pooled-cost-v1": (
        (
            Kind.POSITION,
            Kind.POOL,
            Kind.BOOKING,
            Kind.FEE_ATTRIBUTION,
            Kind.OPENING_LOT,
            Kind.COMMODITY,
        ),
        "units_and_book_commodity",
    ),
    "corporate-action-v1": (
        (
            Kind.CORPORATE_ACTION,
            Kind.ACTION_SCOPE,
            Kind.POSITION,
            Kind.BOOKING,
            Kind.COMMODITY,
        ),
        "units_and_book_commodity",
    ),
}


def applied_derivations(*, pooled: bool) -> tuple[str, ...]:
    """Every algorithm a build runs; pooling only when a pool is declared."""
    return tuple(
        identifier
        for identifier in _DEFINITIONS
        if pooled or identifier != "pooled-cost-v1"
    )


def derivation_catalog(
    project: Project, identifiers: Sequence[str]
) -> tuple[list[dict[str, object]], dict[str, object]]:
    """Render the definitions and declaration bindings for the selected algorithms."""
    if (
        not identifiers
        or len(identifiers) != len(set(identifiers))
        or not set(identifiers) <= _SCOPES.keys()
    ):
        code = "derivation_inventory"
        raise ContractError(code, "build")
    definitions = {
        identifier: _DEFINITIONS[identifier] for identifier in sorted(identifiers)
    }
    entries: list[dict[str, object]] = [
        {
            "derivation_id": identifier,
            "algorithm": identifier.rsplit("-v", 1)[0],
            "version": str(definition["version"]),
            "declaration_ids": sorted(
                item.revision.value
                for item in project.declarations
                if item.kind in _SCOPES[identifier][0]
            ),
            "units": _SCOPES[identifier][1],
            "content_digest": byte_digest(
                encode_json(definition, integer_strings=False)
            ),
        }
        for identifier, definition in definitions.items()
    ]
    return entries, {"schema_version": 1, "definitions": definitions}
