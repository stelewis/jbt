"""Strict canonical decoding of journal custody metadata."""

from __future__ import annotations

from typing import TYPE_CHECKING

from jbt.artifacts.documents import (
    decode_artifact_document,
    decode_canonical_document,
    narrow,
    validate_artifact_document,
)
from jbt.contracts.schemas.journal import (
    journal_entry_schema,
    journal_head_schema,
)
from jbt.domain.ids import EntityId, SemanticKey
from jbt.domain.journal import (
    DecisionKind,
    JournalEntry,
    JournalHead,
    JournalOperation,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


def _text(document: Mapping[str, object], name: str) -> str:
    return narrow(document[name], str, "journal_text", name)


def _nullable_text(document: Mapping[str, object], name: str) -> str | None:
    return None if document[name] is None else _text(document, name)


def _sequence(document: Mapping[str, object]) -> int:
    return narrow(document["sequence"], int, "journal_sequence", "sequence")


def decode_entry(payload: bytes) -> JournalEntry:
    """Decode one sealed header, not its separately retained decision body."""
    document = decode_artifact_document(payload, "journal_entry", journal_entry_schema)
    return JournalEntry(
        sequence=_sequence(document),
        previous_entry_digest=_nullable_text(document, "previous_entry_digest"),
        entity=EntityId(_text(document, "entity_id")),
        key=SemanticKey(_text(document, "declaration_key")),
        kind=DecisionKind(_text(document, "kind")),
        operation=JournalOperation(_text(document, "operation")),
        prior_entry_digest=_nullable_text(document, "prior_entry_digest"),
        reviewed_attempt_digest=_text(document, "reviewed_attempt_digest"),
        reason=_text(document, "reason"),
        payload_digest=_nullable_text(document, "payload_digest"),
    )


def decode_head(payload: bytes) -> JournalHead:
    """Decode the exact committed prefix, including an explicitly empty head."""
    return read_head(decode_canonical_document(payload, "journal_head"))


def read_head(document: Mapping[str, object]) -> JournalHead:
    """Validate a head embedded in an input selection or review report."""
    validate_artifact_document(document, "journal_head", journal_head_schema)
    return JournalHead(
        sequence=_sequence(document),
        entry_digest=_nullable_text(document, "entry_digest"),
    )
