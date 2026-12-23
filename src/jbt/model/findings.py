"""Closed reasons that block or qualify a determination."""

from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from jbt.domain.ids import RecordId, SemanticKey


class FindingCode(StrEnum):
    """Closed reasons that prevent or qualify a quantity determination."""

    ACTION_TERMS = "action_terms"
    ACTION_EVIDENCE = "action_evidence"
    ACTION_SCOPE = "action_scope"
    ACTION_UNITS = "action_units"
    ACTION_BASIS = "action_basis"
    ACTION_SETTLEMENT = "action_settlement"
    ACTION_RESIDUAL = "action_residual"

    UNBOUND = "unbound_section"
    AMBIGUOUS_BINDING = "ambiguous_section_binding"
    SYMBOL = "symbol_unresolved"
    SYMBOL_DISAGREEMENT = "symbol_scope_disagreement"
    SYMBOL_AMBIGUOUS = "symbol_ambiguous"
    SYMBOL_VALIDITY = "symbol_out_of_validity"
    POSITION = "position_unresolved"
    POSITION_AMBIGUOUS = "position_ambiguous"
    SCOPE = "assertion_scope_unresolved"
    SCOPE_AMBIGUOUS = "assertion_scope_ambiguous"
    KEY_CONFLICT = "source_key_conflict"
    OVERLAP = "unresolved_overlap"
    SOURCE_REVISION = "source_revision_conflict"
    AUTHORITY = "source_authority_conflict"
    IDENTITY = "identity_decision_unsupported"
    RULE = "rule_semantics_unsupported"
    RULE_UNUSED = "rule_unused"
    RULE_SHADOWED = "rule_shadowed"
    RULE_REDUNDANT = "rule_redundant"
    TIME = "source_time_interpretation_unavailable"
    DATE = "event_date_unavailable"
    CONTENT = "source_content_unsupported"
    UNCLASSIFIED = "unclassified"
    GUARD = "correction_guard_failed"
    CONFLICT = "correction_assignment_conflict"
    REDUNDANT = "correction_redundant"
    SPLIT = "correction_split_invalid"
    CORRECTION_DATE = "correction_effective_date_required"
    CATEGORY_TARGET = "category_requires_boundary_leg"
    CATEGORY_UNKNOWN = "category_not_registered"
    DECISION_INVALID = "decision_invalid"
    PENDING = "pending_unconfirmed"
    TRANSFER_INVALID = "transfer_invalid"
    TRANSFER_OWNERSHIP = "transfer_leg_claimed"
    TRANSIT = "transit_position_unresolved"
    LINK = "link_invalid"
    MISSING_ORDER = "missing_order"
    ORDER_CYCLE = "order_cycle"
    SEQUENCE_EVIDENCE = "invalid_source_sequence"
    PROPERTY_NEGATIVE = "property_negative_quantity"
    BOOKING_POLICY = "booking_measurement_unsupported"
    BOOKING_SHAPE = "unsupported_booking_shape"
    BOOKING_BALANCE = "unbalanced_booking_weights"
    ADOPTION_CROSSING = "authored_movement_crosses_adoption_boundary"
    OPENING_POINT = "adoption_opening_point_unavailable_or_incompatible"
    OPENING_LOTS = "opening_lots_missing_or_inconsistent"
    OPENING_BASIS_UNKNOWN = "adoption_opening_basis_unknown"
    INVENTORY_SHORTAGE = "insufficient_inventory"
    AMBIGUOUS_LOT = "ambiguous_lot"
    BROKER_LOT = "broker_lot_unavailable"
    BROKER_MATCH = "broker_match_units_disagree"
    ACQUISITION_DATE = "acquisition_date_unknown"
    BASIS_UNKNOWN = "required_basis_unknown"
    STATED_TOTAL = "stated_total_disagrees_with_unit_price"
    FEE_POLICY = "fee_attribution_missing_or_unsupported"
    SELECTION_INVALID = "lot_selection_inapplicable"
    SELECTION_UNUSED = "lot_selection_unused"
    SELECTION_REQUIRED = "lot_selection_required"
    TRANSFER_INVENTORY = "transfer_inventory_incompatible"
    POOL_POLICY = "pool_policy_missing_or_incompatible"
    POOL_ELIGIBILITY = "pool_origin_ineligible"
    POOL_CONVERSION = "pool_component_conversion_invalid_or_missing"


@dataclass(frozen=True, slots=True)
class Finding:
    """A scoped concern; blocking prevents resolution, not evidence retention."""

    code: FindingCode
    scope: SemanticKey | RecordId
    blocking: bool

    @property
    def severity(self) -> str:
        """Separate informational redundancy from actionable review warnings."""
        if self.blocking:
            return "error"
        return (
            "info"
            if self.code in {FindingCode.REDUNDANT, FindingCode.RULE_REDUNDANT}
            else "warning"
        )


def revision_conflict(scope: SemanticKey | RecordId) -> Finding:
    """Malformed source-stated revision evidence blocks its scope."""
    return Finding(FindingCode.SOURCE_REVISION, scope, blocking=True)
