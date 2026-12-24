from __future__ import annotations

from typing import cast

import pytest

from jbt.extraction import CONTRACT_VERSION, ExtractionContext, ExtractionError, extract

_DIGEST = "a" * 64


class _StubImporter:
    contract_version = CONTRACT_VERSION
    profile = "stub"
    profile_version = 1
    maximum_bytes = 16

    def __init__(
        self, result: dict | None = None, *, error: Exception | None = None
    ) -> None:
        self._result = result
        self._error = error

    def extract(self, data: bytes, context: ExtractionContext) -> dict:
        _ = data
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return self._result
        return {
            "source_scope_id": context.source_scope_id,
            "source_blob_digest": context.source_blob_digest,
            "importer_id": context.importer_id,
        }


def test_extract_returns_isolated_copy_for_matching_context() -> None:
    ctx = ExtractionContext("bank-feed", _DIGEST, "stub")
    shared = {
        "source_scope_id": "bank-feed",
        "source_blob_digest": _DIGEST,
        "importer_id": "stub",
        "records": [],
    }
    output = extract(_StubImporter(shared), b"ok", ctx)
    output["records"].append("mutated")
    assert shared["records"] == []


def test_extract_rejects_non_bytes_and_oversized_input() -> None:
    ctx = ExtractionContext("bank-feed", _DIGEST, "stub")
    with pytest.raises(ExtractionError, match="source_bytes_required"):
        extract(_StubImporter(), cast("bytes", "not-bytes"), ctx)
    with pytest.raises(ExtractionError, match="source_size_limit"):
        extract(_StubImporter(), b"x" * 17, ctx)


def test_extract_rejects_mismatched_context_and_wraps_adapter_errors() -> None:
    ctx = ExtractionContext("bank-feed", _DIGEST, "stub")
    bad = {
        "source_scope_id": "other-scope",
        "source_blob_digest": _DIGEST,
        "importer_id": "stub",
    }
    with pytest.raises(ExtractionError, match="extraction_context_mismatch"):
        extract(_StubImporter(bad), b"ok", ctx)
    with pytest.raises(ExtractionError, match="importer_extraction"):
        extract(_StubImporter(error=ValueError("bad format")), b"ok", ctx)
