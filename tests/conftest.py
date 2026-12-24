from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from jbt.app.vault import sha256_bytes
from jbt.extraction import ExtractionContext
from jbt.importers.ofx import importer

if TYPE_CHECKING:
    from jbt.observations.model import Extraction


@pytest.fixture
def extraction_documents() -> tuple[Extraction, ...]:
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
