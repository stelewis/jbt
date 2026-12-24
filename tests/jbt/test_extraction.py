from __future__ import annotations

from typing import cast

import pytest

from jbt.extraction import CONTRACT_VERSION, ExtractionContext, ExtractionError, extract
from jbt.observations.model import Extraction

_DIGEST = "a" * 64


class _StubImporter:
    contract_version = CONTRACT_VERSION
    profile = "stub"
    profile_version = 1
    maximum_bytes = 16

    def __init__(
        self, result: object = None, *, error: Exception | None = None
    ) -> None:
        self._result = result
        self._error = error

    def extract(self, data: bytes, context: ExtractionContext) -> Extraction:
        _ = (data, context)
        if self._error is not None:
            raise self._error
        if self._result is not None:
            return cast("Extraction", self._result)
        return Extraction((), (), ())


def test_extract_returns_typed_extraction() -> None:
    ctx = ExtractionContext("bank-feed", _DIGEST, "stub")
    expected = Extraction((), (), ())
    assert extract(_StubImporter(expected), b"ok", ctx) is expected


def test_extract_rejects_non_bytes_and_oversized_input() -> None:
    ctx = ExtractionContext("bank-feed", _DIGEST, "stub")
    with pytest.raises(ExtractionError, match="source_bytes_required"):
        extract(_StubImporter(), cast("bytes", "not-bytes"), ctx)
    with pytest.raises(ExtractionError, match="source_size_limit"):
        extract(_StubImporter(), b"x" * 17, ctx)


def test_extract_rejects_wrong_return_type_and_wraps_adapter_errors() -> None:
    ctx = ExtractionContext("bank-feed", _DIGEST, "stub")
    with pytest.raises(ExtractionError, match="extraction_type_required"):
        extract(_StubImporter({"not": "an-extraction"}), b"ok", ctx)
    with pytest.raises(ExtractionError, match="importer_extraction"):
        extract(_StubImporter(error=ValueError("bad format")), b"ok", ctx)
