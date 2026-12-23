"""Read captured project intent and retained extract selections."""

from dataclasses import dataclass, field, replace
from datetime import date
from itertools import pairwise
from typing import TYPE_CHECKING

from jsonschema import ValidationError

from jbt.artifacts.documents import decode_extraction
from jbt.contracts.declarations import validate_declaration
from jbt.contracts.primitives import ContractError, require
from jbt.contracts.project import validate_registries
from jbt.contracts.rules import field_registry, validate_rule_matches
from jbt.contracts.schemas.engine import validate_builtin
from jbt.contracts.schemas.project import configuration_schema, project_schema
from jbt.contracts.values import (
    boolean,
    document,
    nullable_text,
    objects,
    string,
    strings,
    text,
)
from jbt.domain.identity import revision_id
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.time import TimeRole
from jbt.model.policy import IgnoredSection, Validity
from jbt.observations.model import CorporateAction, Transaction
from jbt.observations.wire import decode_wire
from jbt.runtime.declarations import DeclarationKind, decode_declaration

if TYPE_CHECKING:
    from collections.abc import Iterable
    from collections.abc import Set as AbstractSet

    from jbt.artifacts.documents import JsonDocument
    from jbt.domain.canonical import JsonValue
    from jbt.observations.wire import BoundExtraction
    from jbt.runtime.declarations import Declaration


@dataclass(frozen=True, slots=True)
class SourceSelection:
    """Selection names custody; accession receipts own scope and importer."""

    accession_id: str
    sections: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class EvidenceSelection:
    """A point, movement row, or report part on one retained receipt."""

    accession_id: str
    section_id: str
    locator: str | None
    part_key: str | None


@dataclass(frozen=True, slots=True)
class Reconciliation:
    """One named comparison with a pinned boundary and evidence selection."""

    id: str
    kind: str
    required: bool
    account: str
    position: str | None
    commodity: str
    basis: str
    start: date
    end: date
    opening: EvidenceSelection | None
    closing: EvidenceSelection | None
    movements: tuple[EvidenceSelection, ...]


@dataclass(frozen=True, slots=True)
class CoverageBasis:
    """A registered balance basis and the civil date role it measures."""

    basis_id: str
    date_role: TimeRole
    measurement: str
    balance_view: str


def select_sections(
    bound: BoundExtraction, chosen: AbstractSet[str]
) -> BoundExtraction:
    """Keep the chosen sections with their records and status evidence."""
    extraction = bound.extraction
    if len(chosen) == len(extraction.sections):
        return bound
    records = tuple(r for r in extraction.records if r.section.section_id in chosen)
    tokens = {
        (record.payload.status, record.event)
        for record in records
        if isinstance(record.payload, Transaction | CorporateAction)
    }
    return replace(
        bound,
        extraction=replace(
            extraction,
            sections=tuple(
                s for s in extraction.sections if s.ref.section_id in chosen
            ),
            records=records,
            status_mappings=tuple(
                m for m in extraction.status_mappings if (m.token, m.event) in tokens
            ),
            unsupported=tuple(
                item
                for item in extraction.unsupported
                if item.section.section_id in chosen
            ),
        ),
    )


def _chosen_sections(
    selection: SourceSelection, bound: BoundExtraction
) -> frozenset[str]:
    existing = frozenset(s.ref.section_id for s in bound.extraction.sections)
    if selection.sections is None:
        return existing
    chosen = frozenset(selection.sections)
    require(chosen <= existing, "source_section_missing", selection.accession_id)
    return chosen


@dataclass(frozen=True, slots=True)
class ExtractInput:
    """One custody receipt, its retained extract and exact section selection."""

    selection: SourceSelection
    document: JsonDocument[dict[str, JsonValue]]
    extract: BoundExtraction
    sections: frozenset[str] = field(init=False, repr=False)

    def __post_init__(self) -> None:
        """Bind the receipt to sections present in the extract."""
        object.__setattr__(
            self, "sections", _chosen_sections(self.selection, self.extract)
        )

    @classmethod
    def from_bytes(cls, selection: SourceSelection, payload: bytes) -> ExtractInput:
        """Read a canonical extract before applying a receipt's selection."""
        retained = decode_extraction(payload)
        return cls(selection, retained, decode_wire(retained.value))

    def selected(self) -> BoundExtraction:
        """Apply this receipt's exact selection without unioning other receipts."""
        return select_sections(self.extract, self.sections)


def selected_extracts(
    extracts: Iterable[ExtractInput],
) -> tuple[BoundExtraction, ...]:
    """Union identical content only after validating each receipt's selection."""
    grouped: dict[bytes, tuple[BoundExtraction, set[str]]] = {}
    for item in extracts:
        _, sections = grouped.setdefault(item.document.content, (item.extract, set()))
        sections.update(item.sections)
    return tuple(
        select_sections(extract, sections) for extract, sections in grouped.values()
    )


@dataclass(frozen=True, slots=True)
class Project:
    """Captured project intent, independent of the working directory."""

    entity: EntityId
    sources: tuple[SourceSelection, ...]
    documents: tuple[SourceSelection, ...]
    declarations: tuple[Declaration, ...]
    configuration: dict[str, JsonValue]
    registries: dict[str, JsonValue]
    as_of: date
    ignored: tuple[IgnoredSection, ...]
    coverage_bases: tuple[CoverageBasis, ...]
    reconciliation: tuple[Reconciliation, ...]

    def of[T: Declaration](self, kind: type[T]) -> tuple[T, ...]:
        """Every revision of one declaration variant, in authored order."""
        return tuple(item for item in self.declarations if isinstance(item, kind))


def _source_selection(value: JsonValue) -> SourceSelection:
    if isinstance(value, str):
        return SourceSelection(value)
    row = document(value)
    return SourceSelection(
        text(row["accession_id"], "accession_id"),
        tuple(sorted(strings(row["sections"], "sections"))),
    )


def _evidence_selection(value: JsonValue) -> EvidenceSelection:
    row = document(value)
    return EvidenceSelection(
        text(row["accession_id"], "accession_id"),
        text(row["section_id"], "section_id"),
        nullable_text(row.get("locator"), "locator"),
        nullable_text(row.get("part_key"), "part_key"),
    )


def _reconciliation(row: dict[str, JsonValue]) -> Reconciliation:
    identifier = text(row["id"], "reconciliation.id")
    start, end = (date.fromisoformat(text(row[key], key)) for key in ("start", "end"))
    require(start < end, "reconciliation_interval", identifier)
    return Reconciliation(
        identifier,
        text(row["kind"], "kind"),
        boolean(row["required"], "required"),
        text(row["account"], "account"),
        nullable_text(row["position"], "position"),
        text(row["commodity"], "commodity"),
        text(row["basis"], "basis"),
        start,
        end,
        None if row["opening"] is None else _evidence_selection(row["opening"]),
        None if row["closing"] is None else _evidence_selection(row["closing"]),
        tuple(
            _evidence_selection(item) for item in objects(row["movements"], "movements")
        ),
    )


def _declaration(
    entity: EntityId,
    item: dict[str, JsonValue],
    observation_fields: tuple[dict[str, JsonValue], ...],
) -> Declaration:
    key = text(item["key"], "declaration.key")
    body = document(item["payload"])
    validate_declaration(body)
    kind = text(body["kind"], key)
    if kind == DeclarationKind.RULE:
        validate_rule_matches(body, observation_fields)
    require(kind in DeclarationKind, "declaration_unsupported", key)
    start, end = (
        None if item[name] is None else date.fromisoformat(text(item[name], key))
        for name in ("valid_from", "valid_to")
    )
    require(
        start is None or end is None or start < end,
        "effective_policy_interval",
        key,
    )
    revision = revision_id(
        entity,
        SemanticKey(key),
        effective_from=start,
        effective_to=end,
        payload=body,
    )
    return decode_declaration(
        body, key=key, revision=revision, validity=Validity(start, end)
    )


def _require_revisions(declarations: tuple[Declaration, ...]) -> None:
    """Revisions of one key share a kind and identity and never overlap."""
    for key in dict.fromkeys(item.key for item in declarations):
        revisions = sorted(
            (item for item in declarations if item.key == key),
            key=lambda item: item.validity.start or date.min,
        )
        for previous, current in pairwise(revisions):
            require(
                previous.kind == current.kind
                and previous.validity.end is not None
                and current.validity.start is not None
                and previous.validity.end <= current.validity.start,
                "declaration_revision_overlap",
                key,
            )
        require(
            len({item.stable_identity for item in revisions}) == 1,
            "declaration_identity_changed",
            key,
        )


def read_project(value: object) -> Project:
    """Reject unsupported input before constructing deterministic operations."""
    raw = document(value)
    try:
        validate_builtin(raw, project_schema)
        validate_builtin(raw["configuration"], configuration_schema)
    except ValidationError as error:
        code = "project_schema"
        raise ContractError(code, "project.json") from error
    entity = EntityId(text(raw["entity_id"], "entity_id"))
    authored_registries = document(raw["registries"])
    require(
        set(authored_registries)
        == {
            "schema_version",
            "observation_fields",
            "status_mappings",
            "source_sequences",
            "coverage_bases",
        },
        "project_registry_fields",
        "project.json",
    )
    registries: dict[str, JsonValue] = {
        **authored_registries,
        "field_registry": [*field_registry()],
    }
    validate_registries(registries)
    observation_fields = objects(registries["observation_fields"], "observation_fields")
    declarations = tuple(
        _declaration(entity, item, observation_fields)
        for item in objects(raw["declarations"], "declarations")
    )
    _require_revisions(declarations)
    sources = tuple(
        _source_selection(item) for item in _array(raw["sources"], "sources")
    )
    require(
        len({s.accession_id for s in sources}) == len(sources),
        "source_selection_unique",
        "sources",
    )
    configuration = document(raw["configuration"])
    reconciliation = tuple(
        _reconciliation(row)
        for row in objects(raw.get("reconciliation", []), "reconciliation")
    )
    require(
        len({target.id for target in reconciliation}) == len(reconciliation),
        "reconciliation_target_unique",
        "reconciliation",
    )
    require(
        configuration["declaration_source_order"] == ["project.json"],
        "declaration_source_order",
        "configuration",
    )
    return Project(
        entity,
        sources,
        tuple(SourceSelection(item) for item in strings(raw["documents"], "documents")),
        declarations,
        configuration,
        registries,
        date.fromisoformat(text(configuration["as_of"], "as_of")),
        tuple(
            IgnoredSection(
                SemanticKey(text(row["source_scope_id"], "scope")),
                SemanticKey(text(row["source_section"], "section")),
                string(row["reason"], "ignore"),
            )
            for row in objects(
                configuration.get("ignored_sections", []), "ignored_sections"
            )
        ),
        tuple(
            CoverageBasis(
                text(row["basis_id"], "basis_id"),
                TimeRole(text(row["date_role"], "date_role")),
                text(row["measurement"], "measurement"),
                text(row["balance_view"], "balance_view"),
            )
            for row in objects(registries["coverage_bases"], "coverage_bases")
        ),
        reconciliation,
    )


def _array(value: JsonValue, location: str) -> list[JsonValue]:
    if not isinstance(value, list):
        code = "array_required"
        raise ContractError(code, location)
    return value
