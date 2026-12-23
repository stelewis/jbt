"""Strict complete-table validation; no missing determination is synthesized."""

from datetime import date
from typing import TYPE_CHECKING

from jbt.contracts.catalog import Tables, table_specs
from jbt.contracts.declarations import decode_declaration
from jbt.contracts.primitives import require
from jbt.contracts.tables.actions import (
    validate_action_applications,
    validate_action_effects,
    validate_action_events,
)
from jbt.contracts.tables.assertions import validate_balances, validate_statements
from jbt.contracts.tables.evidence import (
    validate_evidence,
    validate_provenance_coverage,
)
from jbt.contracts.tables.fees import (
    validate_conversions,
    validate_fees,
    validate_inventory_fees,
)
from jbt.contracts.tables.identities import validate_event_support, validate_identities
from jbt.contracts.tables.inventory import (
    replay_inventory,
    validate_allocations,
    validate_disposals,
    validate_inventory_changes,
)
from jbt.contracts.tables.links import validate_links
from jbt.contracts.tables.participation import validate_participation
from jbt.contracts.tables.positions import (
    validate_lineage,
    validate_lot_identities,
    validate_positions,
)
from jbt.contracts.tables.snapshot import index_tables
from jbt.contracts.tables.temporal import (
    validate_event_times,
    validate_intervals,
    validate_symbol_resolution,
)
from jbt.domain.identity import revision_id
from jbt.domain.ids import EntityId, SemanticKey

if TYPE_CHECKING:
    from jbt.contracts.tables.snapshot import Snapshot


def _declaration_revisions(snapshot: Snapshot) -> None:
    for declaration in snapshot.tables["declarations"]:
        payload = decode_declaration(declaration["payload_json"])
        require(
            payload["kind"] == declaration["declaration_kind"],
            "declaration_kind",
            "declarations",
        )
        valid_from = declaration["valid_from"]
        valid_to = declaration["valid_to"]
        revision = revision_id(
            EntityId(declaration["entity_id"]),
            SemanticKey(declaration["declaration_key"]),
            effective_from=date.fromisoformat(valid_from) if valid_from else None,
            effective_to=date.fromisoformat(valid_to) if valid_to else None,
            payload=payload,
        ).value
        require(
            declaration["declaration_id"] == revision
            and declaration["revision_digest"] == revision,
            "declaration_revision_identity",
            "declarations",
        )


def validate_tables(tables: Tables) -> None:
    """Validate a complete snapshot, including typed empty tables.

    External custody/registry references require manifest validation as well.
    This validates supplied decisions, never selecting inventory or prices.
    """
    specs = table_specs()
    snapshot = index_tables(tables, specs)
    _declaration_revisions(snapshot)
    validate_participation(snapshot)
    validate_positions(snapshot)
    validate_lineage(snapshot)
    validate_lot_identities(snapshot)
    by_allocation = validate_inventory_changes(snapshot)
    validate_allocations(snapshot, by_allocation)
    validate_disposals(snapshot)
    validate_event_times(snapshot)
    validate_balances(snapshot)
    validate_intervals(snapshot)
    validate_symbol_resolution(snapshot)
    validate_statements(snapshot)
    validate_action_events(snapshot)
    validate_action_effects(snapshot)
    validate_identities(snapshot)
    validate_event_support(snapshot)
    validate_evidence(snapshot, specs)
    validate_fees(snapshot)
    validate_inventory_fees(snapshot)
    validate_conversions(snapshot, by_allocation)
    replay_inventory(snapshot)
    validate_links(snapshot)
    validate_action_applications(snapshot, by_allocation)
    validate_provenance_coverage(snapshot, specs)
