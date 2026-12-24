from pathlib import Path

import pytest

from jbt.app.vault import sha256_bytes
from jbt.extraction import ExtractionContext
from jbt.importers.ofx import importer


@pytest.fixture
def extraction_documents() -> tuple[dict, ...]:
    directory = Path(__file__).parent / "jbt" / "importers" / "fixtures_synthetic"
    result = []
    for name in ("prior.ofx", "main.ofx"):
        raw = (directory / name).read_bytes()
        result.append(
            importer.extract(
                raw, ExtractionContext("bank-feed", sha256_bytes(raw), "ofx")
            )
        )
    return tuple(result)
